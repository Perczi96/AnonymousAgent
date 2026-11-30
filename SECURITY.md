# Security policy

Nemo is a powerful local agent. Treat tool execution, browser automation, MCP connections, and unrestricted access as high-impact capabilities.

- Keep LAN access disabled unless needed.
- If LAN access is enabled, use the optional PIN and understand that the generated local TLS certificate is self-signed.
- Never expose the application directly to the public Internet.
- Never publish runtime data, provider keys, sessions, browser profiles, logs, or personal workspace files.
- Report security issues privately to the repository maintainer once a public contact is established.