/**
 * ESLint 9 flat configuration for the Autopilot Platform Vue 3 + TypeScript frontend.
 *
 * Baseline rules enforce unused variable hygiene and flag stray console calls across
 * `.ts`, `.tsx`, `.vue`, and `.mjs` source files. When extending with full TypeScript
 * or Vue SFC AST parsing, layer `typescript-eslint` and `eslint-plugin-vue` flat
 * presets ahead of the custom rules block below.
 */
export default [
  {
    name: "autopilot/ignores",
    ignores: ["dist/**", "node_modules/**", "coverage/**", "*.d.ts"],
  },
  {
    name: "autopilot/source-rules",
    files: ["src/**/*.{ts,tsx,vue,js,mjs}"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "module",
    },
    rules: {
      "no-unused-vars": [
        "warn",
        {
          argsIgnorePattern: "^_",
          varsIgnorePattern: "^_",
          caughtErrorsIgnorePattern: "^_",
        },
      ],
      "no-console": [
        "warn",
        {
          allow: ["warn", "error"],
        },
      ],
    },
  },
];
