# ChatGPT Secure MCP Tunnel OAuth preflight rejects an OAuth-ready connector after the local discovery chain completes successfully

## Summary

When creating a custom App in ChatGPT Developer Mode with an existing OpenAI Secure MCP Tunnel and selecting OAuth, ChatGPT reports:

> MCP server ... does not implement OAuth

The message appears before any authorization page is shown, and no temporary App is created.

The locally observable tunnel chain completed successfully and all observed response POST operations were accepted with HTTP 200, while ChatGPT still classified the hosted tunnel endpoint as not implementing OAuth.

We cannot observe the exact internal hosted-product condition that produced this classification.

## Case identifiers

- Trigger time (UTC): `2026-08-31T13:26:42.4065927Z`
- Tunnel ID: `<TUNNEL_ID>`
- ChatGPT account or workspace: owner to provide privately
- Local tunnel client: `0.0.11+8d55683eeef80bc5e360d95abf4692454fafc615`

## Observed behavior

1. The existing Secure MCP Tunnel was selected in the custom App creation dialog.
2. OAuth was selected as the authentication method.
3. Create was clicked once.
4. ChatGPT displayed the error above.
5. No authorization page became visible.
6. No temporary App was created.

## What the local evidence establishes

Immediately before the Host action, OAuth startup discovery had registered one authorization server, Harpoon was enabled with one target, and the tunnel health and readiness endpoints returned HTTP 200.

The bounded liveness record covered 617.9 seconds with 619 samples, zero missing samples, and zero unhealthy samples. The nearest healthy observations were 0.776 seconds before and 0.243 seconds after the trigger.

The sanitized control-plane trace contains a continuous sequence from 7 through 59: 53 events, zero sequence gaps, 12 received control-plane commands, 12 dispatcher deliveries, five Harpoon passes, and 12 response POST operations accepted with HTTP 200. It records zero response POST failures.

These facts establish the successful locally observable portion of the tunnel path. They do not expose the final hosted-product decision logic.

## Request to OpenAI

Could you correlate the hosted connector / tunnel-service logs for the provided tunnel and trigger timestamp, and identify which hosted OAuth preflight condition caused ChatGPT to classify the endpoint as not implementing OAuth after the local discovery responses had been accepted?

## Evidence boundary

- The authoritative CASE_D evidence establishes the trigger-window local state, liveness, trace continuity, and Host-visible outcome.
- The desktop PNG is presentation-quality evidence of the Host-visible error and App-creation UI context. It is not used to time-bind the CASE_D trace or to establish OAuth-ready conditions by itself.
- The evidence does not prove that the OpenAI control plane dropped a response, that Auth0 failed, or that the tunnel client is generally broken.
- The exact hosted condition that produced the classification remains unobservable from the local side.

## Related public context

The [OpenAI Secure MCP Tunnel documentation](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) describes the tunnel client polling for work, forwarding requests locally, returning responses, and carrying OAuth discovery through the tunnel while preserving upstream authorization metadata. The [OpenAI MCP authentication documentation](https://developers.openai.com/plugins/build/auth) describes Protected Resource Metadata, authorization-server discovery, and the metadata checks that precede launching an authorization flow.

We also reviewed [openai/tunnel-client issue #26](https://github.com/openai/tunnel-client/issues/26), which reported the same user-facing error for a Harpoon RFC 9728 resource-rewrite mechanism. The installed source already contains the corresponding preservation fix, and the captured CASE_D run progressed beyond that specific mechanism. We therefore do not believe this is a reproduction of that exact bug; the issue is included only as related public context.

## Proposed first-round attachments

Attach only these three byte-exact EvidenceStore objects after independent review:

1. Sanitized control-plane trace — 16,784 bytes.
2. Sanitized liveness trace — 337,860 bytes.
3. Native desktop PNG — 222,127 bytes, 1295 x 1193.

The internal observer executable and the superseded lower-quality screenshot are intentionally excluded.
