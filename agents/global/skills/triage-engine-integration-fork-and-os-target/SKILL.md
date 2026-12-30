---
name: triage-engine-integration-fork-and-os-target
description: >
  Due-diligence triage before claiming "engine X can run artefact Z via launcher Y":
  prove X's actual identity (fork? library-built?), OS target, and build state, and
  first rule out that the model name is already served by a DIFFERENT deployed engine.
version: 1.0.0
tags: [investigation, engine-integration, due-diligence, os-target]
triggers:
  - "get <repo> running with <artefact> using <autoloader/launcher>"
  - "is <engine> a fork of llama.cpp / already integrated?"
  - "new backend / new engine card for X"
  - "investigate integrating a model repo into the autoloader"
related: "[[map-launch-contract-by-executing-launcher-code]], [[prove-live-binary-identity-before-repro]]"
confidence: verified
---

# Triage engine-integration: fork? OS target? already served elsewhere?

Goal: answer "can engine X run artefact Z via launcher Y" without a false "yes" or "no".
The costliest error is a confidently-wrong report built on the wrong premise about what X *is*.

## Step 1 — Rule out model-name collision BEFORE analyzing X

A single model name can be served by 2-3 unrelated engines. Grep the launcher tree for the
**model name** (not just the repo name) and classify every hit by which engine actually serves it:
- a *native model implementation inside another engine* (e.g. ninfer's `src/models/<name>/`)
- a *GGUF path* (engine=llama sidecar cards + `llama_server` config block)
- the *repo under investigation* (its own card + its own engine block)
If the model already runs via a deployed engine, say so first — integration of X may be redundant.
Do NOT assume engine_names list in config == all ways the model can run; per-model sidecar
`*.gguf.json` cards and the top-level `llama_server` block are separate dispatch paths.

## Step 2 — Establish X's identity from .gitmodules + top-level CMake, not the README's prose

- `.gitmodules` + grep `add_subdirectory` answers "is X a fork of Y?" directly. A submodule of Y
  that is **not** `add_subdirectory`'d by CMake (e.g. "build-time-only for a packer script") means
  NOT a fork. Quote the README line AND confirm with the CMake grep — prose claims drift.
- `project(X LANGUAGES ...)` + `find_package` + the executable targets tell you what actually builds.
- Enumerate `add_executable`/`add_library` and map argv: which source file owns `main()`/server?
  Read the usage string **and** the real initializer constants (defaults for port/ctx/etc. live in code,
  not just the help text).

## Step 3 — OS target: trust the engine source, not the packer/tooling

- Grep the **engine** source for portability markers: `_WIN32`/`windows.h` (absent) and
  `<unistd.h>`/`<fcntl.h>`/`<sys/*.h>` (POSIX-only headers). POSIX includes + no `_WIN32` guards =
  Linux/macOS-targeted engine.
- CMake tells you the platform idiom: `BUILD_RPATH /opt/...` and `-mavx2/-mfma` (GCC) ⇒ Unix toolchain.
- **Do not generalize from the *packer/script* to the *engine*.** A Python build/pack tool may list
  `.dll`/`.exe` candidates (cross-platform) while the engine it packages is POSIX-only. Verify the
  "no Windows path" claim by grepping the *engine* for Windows markers, and quote the exact line —
  a regex like `\.so\b` will silently miss a `.dll` on an adjacent line and produce a false negative.
  When a claim rests on a negative, paste the grep pattern used; near-miss regexes are the common cause.

## Step 4 — Build state is a first-class fact

- Check for `build*/`, `bin/`, `out/` and a recursive `*.exe`/`*.dll`/`*.so` search. Absence of both
  build dirs AND binaries ⇒ never compiled here; the artefact was produced elsewhere (assume WSL/Docker,
  flag as assumption). `git submodule status` leading `-` ⇒ submodules empty ⇒ build cannot run without
  `submodule update --init` first.
- Confirm the live launcher has **no engine block and no card** for X, and no X process — a clean
  negative on integration status needs the grep pasted, scoped to config + cards dir.

## Step 5 — Launcher compatibility is the real gate

An autoloader that spawns **native Windows `.exe`** argv cannot run a Linux ELF binary; existing engine
blocks rarely have a WSL/remote pattern. State this explicitly: the OS-target finding from Step 3 plus the
launcher model = whether integration is feasible as-is. If the engine needs a restart to pick up a new
engine block (config loaded at process startup), note it — cards (`extra_args`) reload but engine blocks
do not.

## Anti-patterns
| Pattern | Why it fails |
|---|---|
| "The model runs on this host" ⇒ "the repo is integrated" | Confuses a different engine serving the same model name with X's integration |
| Calling a submodule fork without grepping add_subdirectory | llama.cpp can be a build-time-only dep, not a fork |
| Inferring OS target from a Python packer's file globs | The packer can be cross-platform while the engine is POSIX-only |
| "never `.dll`" from a `\.so\b` grep | Silent false negative on an adjacent `.dll` line |
| Trusting README defaults for port/ctx | Real constants live in the initializer code |
