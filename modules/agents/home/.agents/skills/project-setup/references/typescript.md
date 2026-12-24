# TypeScript project setup

- **Bun** is the package manager, script runner and test runner. Commit the
  text `bun.lock` and install with `bun install --frozen-lockfile` in hooks
  and CI. A multi-package repository uses Bun workspaces from the root
  `package.json`.
- **Vue:** scaffold with `create-vue` (Vite and TypeScript), extend
  `@vue/tsconfig` with `strict: true`, and type-check with
  `vue-tsc --noEmit`. **React:** React 19 on Vite, type-checked with
  `tsc --noEmit`. Vite does not type-check.
- **Format and lint** with Biome. forge's hook ids are `biome` and `tsc`.
- **shadcn (React) and shadcn-vue:** the CLI adds component source to the
  repository, recorded in `components.json`, on Tailwind v4. Editing that
  source is the coding skill.
- **Convex:** `convex/schema.ts` is the data contract. Write and commit it
  before the functions. Test with `convex-test` on Vitest's edge-runtime
  environment; it does not run under `bun test`. Vue binds through the
  community `convex-vue` package. Function rules are the coding skill.
