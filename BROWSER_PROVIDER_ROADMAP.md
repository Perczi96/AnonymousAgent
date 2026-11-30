# Browser provider roadmap

## Terms
- Chrome and Chromium are browsers in the Chromium family.
- Playwright is an automation framework that can control Chromium, Firefox, and WebKit; it is not itself a browser.
- The current Nemo automation provider uses Chrome DevTools Protocol (CDP), supporting Chrome and Chromium.
- Settings already allow Auto, Chrome, or Chromium selection. Auto prefers Chromium on Linux and Chrome on Windows.
- Firefox is displayed as a disabled future option. It is not implemented yet.

## Proposed selectable providers
1. CDP / Chrome — attach to an explicitly launched Chrome with a dedicated Nemo profile.
2. CDP / Chromium — same CDP interface, using the Chromium executable.
3. Playwright / Chromium — managed or persistent context for sites requiring Playwright APIs.
4. Playwright / Firefox — only after the Playwright provider is implemented and its browser binary is installed.
5. Playwright / WebKit — optional future provider.

## Adapter contract
Keep the agent's tool names and schemas stable. A browser adapter should expose tab listing, tab creation, navigation, DOM read, click, type/fill, select, wait, screenshot, frame discovery, upload, and diagnostics. Provider-specific features should be capability-reported instead of silently pretending they work.

## Implementation rules
- CDP provider remains available and is not rewritten as a side effect of adding Playwright.
- Browser provider and executable selection are explicit in settings; Auto is a convenience mode.
- Use a dedicated profile per provider; never reuse a user's personal Chrome/Firefox profile.
- Browser tests run on disposable profiles and isolated ports, not the running user's browser.
- No content censorship, anti-bot manipulation, or additional agent behavior restrictions are introduced as part of the provider work.