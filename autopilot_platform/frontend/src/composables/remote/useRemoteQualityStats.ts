import { remoteStreamStats } from "./useRemoteStream";

export function useRemoteQualityStats() {
  let statsTimer: number | null = null;
  let lastStatsBytes = 0;
  let lastStatsTs = 0;

  async function collectWebRtcStats(pc: RTCPeerConnection | null) {
    if (!pc) return;
    const report = await pc.getStats();
    const candidates = new Map<string, Record<string, unknown>>();
    let selectedPair: Record<string, unknown> | null = null;
    report.forEach((raw) => {
      const stat = raw as unknown as Record<string, unknown>;
      const type = String(stat.type || "");
      if (type === "local-candidate" || type === "remote-candidate") {
        candidates.set(String(stat.id || ""), stat);
      }
      if (
        type === "candidate-pair" &&
        (stat.selected === true ||
          (stat.nominated === true && String(stat.state || "") === "succeeded"))
      ) {
        selectedPair = stat;
      }
      if (type === "inbound-rtp" && String(stat.kind || stat.mediaType || "") === "video") {
        const now = Number(stat.timestamp || performance.now());
        const bytes = Number(stat.bytesReceived || 0);
        if (lastStatsTs > 0 && now > lastStatsTs && bytes >= lastStatsBytes) {
          remoteStreamStats.bitrateKbps =
            ((bytes - lastStatsBytes) * 8) / (now - lastStatsTs);
        }
        lastStatsBytes = bytes;
        lastStatsTs = now;
        remoteStreamStats.fps = Number(stat.framesPerSecond || 0);
        remoteStreamStats.framesDecoded = Number(stat.framesDecoded || 0);
        remoteStreamStats.framesDropped = Number(stat.framesDropped || 0);
        remoteStreamStats.packetsLost = Number(stat.packetsLost || 0);
      }
      if (type === "remote-inbound-rtp") {
        remoteStreamStats.rttMs = Number(stat.roundTripTime || 0) * 1000;
      }
    });
    if (selectedPair) {
      const pair = selectedPair as Record<string, unknown>;
      const local = candidates.get(String(pair.localCandidateId || ""));
      const remote = candidates.get(String(pair.remoteCandidateId || ""));
      remoteStreamStats.iceType = String(local?.candidateType || "");
      remoteStreamStats.candidatePair = [
        local?.candidateType,
        local?.protocol,
        remote?.candidateType,
      ]
        .filter(Boolean)
        .join(" / ");
      if (pair.currentRoundTripTime) {
        remoteStreamStats.rttMs = Number(pair.currentRoundTripTime) * 1000;
      }
    }
  }

  function startStatsPolling(getPc: () => RTCPeerConnection | null, intervalMs = 2000) {
    stopStatsPolling();
    statsTimer = window.setInterval(() => void collectWebRtcStats(getPc()), intervalMs);
  }

  function stopStatsPolling() {
    if (statsTimer != null) {
      window.clearInterval(statsTimer);
      statsTimer = null;
    }
  }

  return {
    collectWebRtcStats,
    startStatsPolling,
    stopStatsPolling,
  };
}
