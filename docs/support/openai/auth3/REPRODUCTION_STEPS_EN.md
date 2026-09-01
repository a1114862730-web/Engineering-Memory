# AUTH-3 Reproduction Steps

These are the product-level steps for OpenAI Support. They intentionally omit the internal observer and diagnostic implementation.

1. Run an OAuth-protected MCP server with valid RFC 9728 Protected Resource Metadata.
2. Start the OpenAI Secure MCP Tunnel after the protected-resource metadata is available.
3. Confirm OAuth discovery registers the authorization server and enables the Harpoon OAuth target.
4. In ChatGPT Developer Mode, create a custom App using the existing Secure MCP Tunnel.
5. Select OAuth authentication.
6. Click Create once.
7. ChatGPT reports `MCP server ... does not implement OAuth` before any authorization page is shown.

Expected behavior: ChatGPT should continue to the authorization flow after accepting the OAuth discovery responses.

Observed behavior: ChatGPT displays the OAuth-not-implemented classification, no authorization page appears, and no temporary App is created.

Reference trigger for OpenAI correlation:

- Timestamp (UTC): `2026-08-31T13:26:42.4065927Z`
- Tunnel ID: `<TUNNEL_ID>`
