"""Design chat services."""
from __future__ import annotations
import asyncio
import json
import logging
from typing import Any, AsyncIterator, Iterator
from sqlalchemy.orm import Session
from autopilot_platform.platform.auth import AuthContext
from autopilot_platform.platform.core.db import init_db, session_factory
from autopilot_platform.platform.design.design_schemas import ChatMessageIn
from autopilot_platform.platform.services.design.chat.sessions import get_session
from autopilot_platform.platform.services.design.chat.prompts import _build_messages, _resolve_call_kwargs, _resolve_model_name
from autopilot_platform.platform.services.design.chat.messages import _persist_turn
from autopilot_platform.platform.services.design.chat.errors import normalize_chat_error
from autopilot_platform.platform.services.design.chat.suggestions import simple_suggestions
from autopilot_platform.platform.services.shared.billing_scope import scope_for_session_id as _scope_for_session_id
from autopilot_platform.platform.ai import ai_usage
from autopilot_platform.platform.ops.runtime_config import design_chunk_size, streaming_enabled

log = logging.getLogger('autopilot_platform.platform.design_chat')
EPHEMERAL_PROJECT_BUCKET = '__ephemeral__'
PLATFORM_ORG_BUCKET = '__platform__'
_CHAT_TEMPLATES: dict[str, dict[str, str]] = {'test_strategy': {'name': '测试策略咨询', 'content': '我需要制定一个测试策略，项目类型是[请描述项目类型]，主要功能包括[请列出主要功能]，请帮我分析应该采用什么测试策略？'}, 'case_review': {'name': '用例评审建议', 'content': '我有一些测试用例需要评审，用例内容如下：\n[请粘贴测试用例]\n\n请帮我分析这些用例是否完整，有什么改进建议？'}, 'bug_analysis': {'name': '缺陷分析指导', 'content': '我遇到了一个缺陷，现象是[请描述缺陷现象]，出现的步骤是[请描述重现步骤]，请帮我分析可能的原因和解决方案。'}, 'automation_advice': {'name': '自动化建议', 'content': '我想对[请描述功能模块]进行自动化测试，目前的技术栈是[请描述技术栈]，请推荐合适的自动化测试方案。'}, 'performance_test': {'name': '性能测试指导', 'content': '我需要对[请描述系统]进行性能测试，预期的用户并发量是[请填写数字]，请帮我制定性能测试方案。'}}
_STOP_SENTINEL = object()


def _open_short_session() -> Session:
    factory = session_factory()
    if factory is None:
        init_db()
        factory = session_factory()
    if factory is None:
        raise RuntimeError('database session factory not initialized')
    return factory()


def prepare_stream_context(db: Session, body: ChatMessageIn, auth: AuthContext) -> dict[str, Any]:
    """在流式开始前的短事务内完成计费作用域、模型参数与 prompt 构建，避免流式期间持有 DB 连接。"""
    project_id, org_id = _scope_for_session_id(db, getattr(body, 'session_id', ''), auth)
    session = get_session(db, body.session_id)
    text = (body.message or '').strip()
    if not text:
        return {'error': normalize_chat_error(ValueError('message 不能为空')), 'project_id': project_id, 'org_id': org_id}
    try:
        model = _resolve_model_name(body, auth=auth)
        call_kwargs = _resolve_call_kwargs(body, auth=auth)
    except Exception as exc:
        err = normalize_chat_error(exc)
        return {'error': {**err, 'content': err['message']}, 'project_id': project_id, 'org_id': org_id}
    try:
        messages = _build_messages(db, session, text, use_knowledge=bool(body.use_knowledge) and bool(session.project_id))
    except Exception as exc:
        err = normalize_chat_error(exc)
        return {'error': {**err, 'content': err['message']}, 'project_id': project_id, 'org_id': org_id}
    return {
        'session_id': session.id,
        'text': text,
        'model': model,
        'call_kwargs': call_kwargs,
        'messages': messages,
        'project_id': project_id,
        'org_id': org_id,
    }


def _persist_turn_short_session(session_id: str, *, user_text: str, assistant_text: str, model_name: str) -> None:
    db = _open_short_session()
    try:
        session = get_session(db, session_id)
        _persist_turn(db, session, user_text=user_text, assistant_text=assistant_text, model_name=model_name)
    finally:
        db.close()


def _next_from_iter(it: Iterator[str]) -> Any:
    try:
        return next(it)
    except StopIteration:
        return _STOP_SENTINEL


async def iter_sse_chunks_async(
    body: ChatMessageIn,
    auth: AuthContext,
    *,
    prepared: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """异步 SSE 流式对话：流式期间不持有 DB Session，仅在起止阶段使用短生命周期 Session。"""
    if prepared is None:
        db = _open_short_session()
        try:
            prepared = prepare_stream_context(db, body, auth)
        finally:
            db.close()
    scope_token = ai_usage.set_ai_billing_scope(
        project_id=str(prepared.get('project_id') or ''),
        org_id=str(prepared.get('org_id') or ''),
    )
    try:
        if prepared.get('error'):
            yield _sse({'type': 'error', **prepared['error']})
            return
        session_id = str(prepared['session_id'])
        text = str(prepared['text'])
        model = str(prepared['model'])
        call_kwargs = dict(prepared['call_kwargs'])
        messages = list(prepared['messages'])

        from autopilot_platform.platform.ai import ai_client  # 延迟：HTTP LLM 客户端

        full = ''
        stream_mode = 'token'
        token_started = False
        buf_step = max(16, min(64, design_chunk_size() // 40 or 24))

        async def _yield_buffered(reason: str) -> AsyncIterator[str]:
            nonlocal full, stream_mode
            stream_mode = 'buffered'
            yield _sse({'type': 'start', 'session_id': session_id, 'model_name': model, 'stream_mode': 'buffered', 'content': reason})
            full = await asyncio.to_thread(ai_client.chat_completions, messages, **call_kwargs)
            for i in range(0, len(full), buf_step):
                chunk = full[i:i + buf_step]
                yield _sse({'type': 'chunk', 'content': chunk, 'session_id': session_id, 'stream_mode': 'buffered'})

        if not streaming_enabled():
            try:
                async for ev in _yield_buffered('运维已关闭流式（AP_ENABLE_STREAMING=0），改用缓冲推送'):
                    yield ev
            except Exception as exc:
                err = normalize_chat_error(exc)
                yield _sse({'type': 'error', **err, 'content': err['message']})
                return
            if not full.strip():
                err = normalize_chat_error(ValueError('模型返回空内容'))
                yield _sse({'type': 'error', **err, 'content': err['message']})
                return
            await asyncio.to_thread(_persist_turn_short_session, session_id, user_text=text, assistant_text=full, model_name=model)
            suggestions = simple_suggestions(full, user_message=text)
            yield _sse({'type': 'end', 'content': full, 'full_response': full, 'session_id': session_id, 'model_name': model, 'stream_mode': stream_mode, 'suggestions': suggestions})
            return

        use_native_async = (
            ai_client.chat_completions_stream
            is getattr(ai_client, '_ORIG_CHAT_COMPLETIONS_STREAM', None)
        )
        try:
            if use_native_async:
                aiter = ai_client.chat_completions_stream_async(messages, **call_kwargs)
                try:
                    try:
                        first = await anext(aiter)
                    except StopAsyncIteration:
                        raise StopIteration
                    token_started = True
                    yield _sse({'type': 'start', 'session_id': session_id, 'model_name': model, 'stream_mode': 'token'})
                    if first:
                        full += first
                        yield _sse({'type': 'chunk', 'content': first, 'session_id': session_id, 'stream_mode': 'token'})
                    async for token in aiter:
                        if not token:
                            continue
                        full += token
                        yield _sse({'type': 'chunk', 'content': token, 'session_id': session_id, 'stream_mode': 'token'})
                finally:
                    aclose = getattr(aiter, 'aclose', None)
                    if callable(aclose):
                        try:
                            import inspect
                            res = aclose()
                            if inspect.isawaitable(res):
                                await res
                        except Exception:  # noqa: BLE001
                            pass
            else:
                stream_iter = ai_client.chat_completions_stream(messages, **call_kwargs)
                try:
                    first = await asyncio.to_thread(_next_from_iter, stream_iter)
                    if first is _STOP_SENTINEL:
                        raise StopIteration
                    token_started = True
                    yield _sse({'type': 'start', 'session_id': session_id, 'model_name': model, 'stream_mode': 'token'})
                    if first:
                        full += first
                        yield _sse({'type': 'chunk', 'content': first, 'session_id': session_id, 'stream_mode': 'token'})
                    while True:
                        token = await asyncio.to_thread(_next_from_iter, stream_iter)
                        if token is _STOP_SENTINEL:
                            break
                        if not token:
                            continue
                        full += token
                        yield _sse({'type': 'chunk', 'content': token, 'session_id': session_id, 'stream_mode': 'token'})
                finally:
                    close_fn = getattr(stream_iter, 'close', None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:  # noqa: BLE001
                            pass
        except StopIteration:
            log.warning('token stream empty, fallback to buffered')
            try:
                async for ev in _yield_buffered('上游流式返回空，已降级为整段生成后再分块推送'):
                    yield ev
            except Exception as exc:
                err = normalize_chat_error(exc)
                yield _sse({'type': 'error', **err, 'content': err['message']})
                return
        except Exception as stream_exc:
            if token_started:
                err = normalize_chat_error(stream_exc)
                yield _sse({'type': 'error', **err, 'content': f"流式中断: {err['message']}"})
                return
            log.warning('token stream unavailable, fallback to buffered: %s', stream_exc)
            try:
                async for ev in _yield_buffered('上游流式不可用，已降级为整段生成后再分块推送'):
                    yield ev
            except Exception as exc:
                err = normalize_chat_error(exc)
                yield _sse({'type': 'error', **err, 'content': err['message']})
                return
        if not full.strip():
            err = normalize_chat_error(ValueError('模型返回空内容'))
            yield _sse({'type': 'error', **err, 'content': err['message']})
            return
        await asyncio.to_thread(_persist_turn_short_session, session_id, user_text=text, assistant_text=full, model_name=model)
        suggestions = simple_suggestions(full, user_message=text)
        yield _sse({'type': 'end', 'content': full, 'full_response': full, 'session_id': session_id, 'model_name': model, 'stream_mode': stream_mode, 'suggestions': suggestions})
    finally:
        ai_usage.reset_ai_billing_scope(scope_token)

def iter_sse_chunks(db: Session, body: ChatMessageIn, auth: AuthContext) -> Iterator[str]:
    """SSE 流式对话（外层只负责计费作用域，避免流式绕过项目/组织日配额）。"""
    project_id, org_id = _scope_for_session_id(db, getattr(body, 'session_id', ''), auth)
    scope_token = ai_usage.set_ai_billing_scope(project_id=project_id, org_id=org_id)
    try:
        yield from _iter_sse_chunks_inner(db, body, auth)
    finally:
        ai_usage.reset_ai_billing_scope(scope_token)

def _iter_sse_chunks_inner(db: Session, body: ChatMessageIn, auth: AuthContext) -> Iterator[str]:
    """优先上游 token 流；失败则降级为整段生成后再分块推送。

    AP_ENABLE_STREAMING=0 时跳过 token 流，直接缓冲推送。
    """
    session = get_session(db, body.session_id)
    text = (body.message or '').strip()
    if not text:
        yield _sse({'type': 'error', **normalize_chat_error(ValueError('message 不能为空'))})
        return
    from autopilot_platform.platform.ai import ai_client  # 延迟：HTTP LLM 客户端
    try:
        model = _resolve_model_name(body, auth=auth)
        call_kwargs = _resolve_call_kwargs(body, auth=auth)
    except Exception as exc:
        err = normalize_chat_error(exc)
        yield _sse({'type': 'error', **err, 'content': err['message']})
        return
    try:
        messages = _build_messages(db, session, text, use_knowledge=bool(body.use_knowledge) and bool(session.project_id))
    except Exception as exc:
        yield _sse({'type': 'error', **normalize_chat_error(exc), 'content': normalize_chat_error(exc)['message']})
        return
    full = ''
    stream_mode = 'token'
    token_started = False
    buf_step = max(16, min(64, design_chunk_size() // 40 or 24))

    def _yield_buffered(reason: str) -> Iterator[str]:
        nonlocal full, stream_mode
        stream_mode = 'buffered'
        yield _sse({'type': 'start', 'session_id': session.id, 'model_name': model, 'stream_mode': 'buffered', 'content': reason})
        full = ai_client.chat_completions(messages, **call_kwargs)
        for i in range(0, len(full), buf_step):
            chunk = full[i:i + buf_step]
            yield _sse({'type': 'chunk', 'content': chunk, 'session_id': session.id, 'stream_mode': 'buffered'})
    if not streaming_enabled():
        try:
            yield from _yield_buffered('运维已关闭流式（AP_ENABLE_STREAMING=0），改用缓冲推送')
        except Exception as exc:
            err = normalize_chat_error(exc)
            yield _sse({'type': 'error', **err, 'content': err['message']})
            return
        if not full.strip():
            err = normalize_chat_error(ValueError('模型返回空内容'))
            yield _sse({'type': 'error', **err, 'content': err['message']})
            return
        _persist_turn(db, session, user_text=text, assistant_text=full, model_name=model)
        suggestions = simple_suggestions(full, user_message=text)
        yield _sse({'type': 'end', 'content': full, 'full_response': full, 'session_id': session.id, 'model_name': model, 'stream_mode': stream_mode, 'suggestions': suggestions})
        return
    try:
        stream_iter = ai_client.chat_completions_stream(messages, **call_kwargs)
        first = next(stream_iter)
        token_started = True
        yield _sse({'type': 'start', 'session_id': session.id, 'model_name': model, 'stream_mode': 'token'})

        def _emit_piece(delta: str) -> Iterator[str]:
            nonlocal full
            if not delta:
                return
            full += delta
            yield _sse({'type': 'chunk', 'content': delta, 'session_id': session.id, 'stream_mode': 'token'})
        yield from _emit_piece(first)
        for token in stream_iter:
            yield from _emit_piece(token)
    except StopIteration:
        log.warning('token stream empty, fallback to buffered')
        try:
            yield from _yield_buffered('上游流式返回空，已降级为整段生成后再分块推送')
        except Exception as exc:
            err = normalize_chat_error(exc)
            yield _sse({'type': 'error', **err, 'content': err['message']})
            return
    except Exception as stream_exc:
        if token_started:
            err = normalize_chat_error(stream_exc)
            yield _sse({'type': 'error', **err, 'content': f"流式中断: {err['message']}"})
            return
        log.warning('token stream unavailable, fallback to buffered: %s', stream_exc)
        try:
            yield from _yield_buffered('上游流式不可用，已降级为整段生成后再分块推送')
        except Exception as exc:
            err = normalize_chat_error(exc)
            yield _sse({'type': 'error', **err, 'content': err['message']})
            return
    if not full.strip():
        err = normalize_chat_error(ValueError('模型返回空内容'))
        yield _sse({'type': 'error', **err, 'content': err['message']})
        return
    _persist_turn(db, session, user_text=text, assistant_text=full, model_name=model)
    suggestions = simple_suggestions(full, user_message=text)
    yield _sse({'type': 'end', 'content': full, 'full_response': full, 'session_id': session.id, 'model_name': model, 'stream_mode': stream_mode, 'suggestions': suggestions})

def _sse(payload: dict[str, Any]) -> str:
    return f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'
