# C04 — VEQTA Operational Desktop / design system

C03 accepted on 74c71863bf1e5cd9e53eeba904a4d0d22581421f: CI #673 SUCCESS, 8 tests, fresh migrations, runtime isolation PASS. C04 CI #674 SUCCESS (revision c260a12a6efed72ed41653893028e29b05679dfc); visual acceptance OPEN. Owner reaffirmed chat mockups as the visual direction.

## Visual contract

Light neutral canvas #f7f8fa, white surface, ink #20242d, muted #626b78, border #dfe3e9, restrained indigo #4355b9. System UI typeface, base 14px, page title 24px, section title 16px, compact controls. Native Bootstrap layout/forms/buttons/tables with a single theme.css, semantic HTML, server-rendered Django templates. No shadows, gratuitous badges, separate dashboard UI, custom component runtime, fixed desktop canvas or nonfunctional menu items. Desktop sidebar 224px; narrow reflow is accessibility, not a mobile product. Visible keyboard focus and skip link. Shared shell and form fields. Page title and actionable controls dominate, labels and metadata secondary.

## Implemented surface

Real login, account, logout, native password change and confirmation; Admin link only for staff. No fabricated work registry/search/counters/registration before their implementation. Global workspace navigation expands with functional slices. Bootstrap CSS and license restored by exact legacy blob SHA; hash verified in CI. No Bootstrap JS/HTMX until an actual interaction needs it. Two simple inline SVG navigation glyphs are local markup, not represented as Lucide assets; use Lucide when justified in subsequent real screens. Django Admin retains native styling. CSS rules for tables/forms form the small design baseline; real registry density assessed at C05. No dependencies added.

Visual acceptance remains OPEN: CI tests HTML, auth/password, assets and prior foundation. No rendered screenshots or browser accessibility measurements claimed in this commit. Verify actual desktop pages at 1024×768 and 1920×1080, keyboard navigation and zoom/reflow before final visual acceptance. DEV/PROD untouched.
