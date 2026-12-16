# Memory Hub interface

This is an operating and reading surface for local, project-scoped Codex and Cursor history. The approved October 27, 2026 refinement keeps the three-column project/list/reader structure while reducing visual decoration.

## Visual rules

- Neutral white content (`#ffffff`) and a quiet off-white project rail (`#f4f5f2`).
- Dark body text (`#292d2a`), readable secondary text (`#626962`), and subtle separators (`#e3e5e0`).
- Retain green (`#37634c`) for primary actions, focus and selection; selected conversation background is `#e8eee7`.
- Use the installed Segoe UI / Microsoft YaHei UI / PingFang SC sans-serif stack. No remote font dependency. Monospace is reserved for paths, IDs and code.
- Body text is 14px with 1.95 line height. Conversation previews are 13px; secondary metadata is 11–12px. Reader text is limited to 76ch.
- Controls share a 5px radius. Conversation records are flat rows; settings use section separators. The project dialog is the only elevated surface.
- No ornamental English labels, concentric-circle graphics, promotional headlines or entrance animations.

## Layout and interaction

- Project rail is 232px, reducing to 200px at 1100px. The conversation list is 300px, expanding to 340px on wide screens.
- At 900px and below, navigation moves above the workspace and conversation list stacks above the reader. Lists and original text retain separate scroll areas.
- Keep full local paths available and wrap long paths and identifiers. Do not truncate original message text.
- Preserve visible keyboard focus and explicit selected navigation states. The project dialog isolates background controls, traps Tab focus, closes with Escape, and restores focus to its opener.
- Preserve existing collection, integration, query, export and backup behavior. UI styling must not change evidence or claim that a historical action has been verified.

## Collaboration board

The board occupies the workspace beside the existing navigation. Its task buttons are an exception to flat conversation rows. Pair every status color with text and an icon. Put tasks awaiting human action first. Keep seven days of completed tasks on the board and expose all terminal states in searchable history.

Use six lanes at 1100px of available board width, three at 700px, two at 476px and one below that. Stack evidence below the timeline under 700px. Preserve full text, wrap long identifiers and keep scrolling local to long evidence. Restore focus to the originating event or card on return. Escape dismisses a pending confirmation before leaving detail. Approval, rejection and cancellation require explicit confirmation bound to the displayed task version. Never infer a session from timestamps or offer drag, dispatch or merge controls.

Run `scripts/run_browser_acceptance.py --collaboration-only` against isolated synthetic data for keyboard, layout, source navigation, evidence and action checks.

## Verification

Use `npm run build` in `frontend`, the existing `tests/test_web.py` tests, and `scripts/run_browser_acceptance.py` with an isolated `MH_ACCEPTANCE_ROOT`. Browser acceptance covers five conversation viewport widths (390, 768, 1024, 1440, 1920), mobile settings/global configuration and dialog keyboard behavior. Screenshot content is synthetic test data.

The built web assets live in `src/memory_hub/web_dist`. A previously installed Windows executable bundles its own assets and needs a new desktop build to receive source changes.
