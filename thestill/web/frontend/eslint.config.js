import js from "@eslint/js";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import tseslint from "typescript-eslint";

// Files tsconfig.json leaves out (tests): type-aware rules cannot run on
// them, because the type checker never sees them.
const TEST_FILES = ["src/**/*.test.{ts,tsx}", "src/test/**"];

export default tseslint.config(
  { ignores: ["dist/", "static/", "node_modules/", "coverage/"] },
  {
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    files: ["src/**/*.{ts,tsx}"],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
    plugins: {
      "react-hooks": reactHooks,
      "react-refresh": reactRefresh,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "react-refresh/only-export-components": [
        "warn",
        { allowConstantExport: true },
      ],
    },
  },
  {
    // The TypeScript side of "no Any". `any` written out already fails
    // (no-explicit-any, from tseslint recommended); these stop an `any`
    // that arrives from a library (response.json(), JSON.parse) spreading
    // into typed code. Read API bodies with readJson() from src/api/http.ts.
    //
    // Pre-existing hits are in eslint-suppressions.json. ESLint fails on
    // any hit beyond those, and on suppressions that no longer match
    // anything: after fixing some, run `npx eslint . --prune-suppressions`.
    files: ["src/**/*.{ts,tsx}"],
    ignores: TEST_FILES,
    languageOptions: {
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
    rules: {
      "@typescript-eslint/no-unsafe-argument": "error",
      "@typescript-eslint/no-unsafe-assignment": "error",
      "@typescript-eslint/no-unsafe-call": "error",
      "@typescript-eslint/no-unsafe-member-access": "error",
      "@typescript-eslint/no-unsafe-return": "error",
      // A promise nobody awaits or catches loses its rejection: the UI
      // shows nothing and the console gets an unhandled-rejection.
      "@typescript-eslint/no-floating-promises": "error",
      "@typescript-eslint/no-misused-promises": [
        "error",
        { checksVoidReturn: { attributes: false } },
      ],
    },
  },
);
