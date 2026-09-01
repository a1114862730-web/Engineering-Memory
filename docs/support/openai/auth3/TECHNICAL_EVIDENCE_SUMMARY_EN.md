# AUTH-3 Technical Evidence Summary

## Environment

- Product surface: ChatGPT Developer Mode, custom App creation.
- Connection: existing OpenAI Secure MCP Tunnel.
- Authentication selection: OAuth.
- Protected resource behavior: valid RFC 9728 Protected Resource Metadata was available before tunnel startup.
- Tunnel client version: `0.0.11+8d55683eeef80bc5e360d95abf4692454fafc615`.
- Official tunnel-client binary SHA-256: `7D3C7D492CE84B52835E11865A835A8A5BCD4A669DEE84E169AA11B314DC952A`.
- Authoritative trigger time: `2026-08-31T13:26:42.4065927Z`.
- Tunnel ID: `<TUNNEL_ID>`.

## Known-good local state

The pre-click gate recorded all of the following:

| Check | Result |
|---|---:|
| Protected Resource Metadata endpoint | HTTP 200 |
| Registered authorization servers | 1 |
| Expected issuer present | Yes |
| Harpoon enabled | Yes |
| Harpoon OAuth targets | 1 |
| Tunnel health endpoint | HTTP 200 |
| Tunnel readiness endpoint | HTTP 200 |
| Main tunnel channel | Healthy |

This is the authoritative CASE_D startup and trigger state. The later desktop PNG is not used to prove these conditions.

## Trigger-window liveness

| Metric | Result |
|---|---:|
| Observation duration | 617.9 seconds |
| Samples | 619 |
| Missing samples | 0 |
| Unhealthy samples | 0 |
| Nearest healthy sample before trigger | 0.776 seconds |
| Nearest healthy sample after trigger | 0.243 seconds |

## Sanitized trace results

| Metric | Result |
|---|---:|
| Sequence range | 7..59 |
| Events | 53 |
| Sequence gaps | 0 |
| Control-plane commands received | 12 |
| Dispatcher deliveries | 12 |
| Harpoon passes | 5 |
| Response POST operations accepted with HTTP 200 | 12 |
| Response POST failures | 0 |

The trace is sanitized and bounded. It demonstrates the locally observable command, dispatch, Harpoon, and response-posting path during the controlled run.

## Host-visible result

ChatGPT displayed `MCP server ... does not implement OAuth` in the custom App creation flow. No authorization page appeared, and no temporary App was created.

The native desktop PNG clearly shows the selected tunnel, OAuth selection, App creation context, and complete red error message. Its authority is limited to the Host-visible error and UI context; it does not independently establish the CASE_D trigger time or pre-click runtime state.

## Evidence boundary

The locally observable tunnel chain completed successfully and all observed response POST operations were accepted with HTTP 200, while ChatGPT still classified the hosted tunnel endpoint as not implementing OAuth.

We cannot observe the exact internal hosted-product condition that produced this classification. In particular, the evidence does not establish which hosted check failed after response acceptance.

The authoritative classification is `OPENAI_HOSTED_TUNNEL_OAUTH_PREFLIGHT_INTERPRETATION_FAILURE`. This names the proven product boundary, not an exact internal OpenAI defect.

## Ruled-out mechanisms

- Trigger-window tunnel unavailability is inconsistent with the continuous liveness record.
- A missing locally observed response POST is inconsistent with the 12 accepted HTTP 200 response operations and zero recorded failures.
- The exact resource-rewrite defect discussed in [openai/tunnel-client issue #26](https://github.com/openai/tunnel-client/issues/26) is not present in the installed source revision. That revision contains the preservation fix, and this run progressed beyond that mechanism.
- The evidence does not support claims that Auth0 is broken, that the tunnel client is generally broken, or that the OpenAI control plane dropped a response.

## What remains unobservable

The local evidence cannot reveal the hosted connector's final OAuth preflight predicate, the hosted interpretation of the accepted discovery responses, or the internal reason ChatGPT selected this user-facing classification. OpenAI must correlate hosted connector and tunnel-service logs using `<TUNNEL_ID>` and `2026-08-31T13:26:42.4065927Z`.

## Public architecture references

- [OpenAI Secure MCP Tunnels](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
- [OpenAI MCP authentication](https://developers.openai.com/plugins/build/auth)
- [Related openai/tunnel-client issue #26](https://github.com/openai/tunnel-client/issues/26)

## Evidence objects

| Artifact | SHA-256 | Bytes | Attachment eligible |
|---|---|---:|---|
| Sanitized control-plane trace | `f8a14540e4461238d484090f1ad7811ffad770d5193ea70176edc729ca15fa91` | 16,784 | Yes |
| Sanitized liveness trace | `2de704a2c22674e5591c36456d3ba8e905623aa43d5f1ccaa8b8ecc39ee53d41` | 337,860 | Yes |
| Native desktop PNG | `b624866d61381b3c8d4d4eff41c477fecf5185c67b91526457e5257ad7891c2b` | 222,127 | Yes |

The formal three-member Support Evidence Set ID and manifest SHA-256 are both `434e7213344188e0b84304f3ec515fcb859b889c0a60f58e779fdcd9f457f144`.
