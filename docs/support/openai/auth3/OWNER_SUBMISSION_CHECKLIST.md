# Owner Submission Checklist

Do not submit this packet until the required independent read-only review has passed.

## Owner-provided private fields

- ChatGPT account email: ______________________________
- Workspace or account type: __________________________
- Tunnel ID: `<TUNNEL_ID>`
- Support case category: ______________________________

Fill these fields only in the private OpenAI Support case. Do not add them to the repository copy.

## Case body

- [ ] Use `OPENAI_SUPPORT_CASE_EN.md` as the primary case narrative.
- [ ] Include the UTC trigger timestamp exactly as written.
- [ ] Replace `<TUNNEL_ID>` only in the private submission.
- [ ] Keep the claim boundary: the local path is proven; the exact hosted condition is not proven.
- [ ] Ask OpenAI to correlate hosted connector and tunnel-service logs.

## First-round attachments

- [ ] Sanitized control-plane trace — SHA-256 `f8a14540e4461238d484090f1ad7811ffad770d5193ea70176edc729ca15fa91`, 16,784 bytes.
- [ ] Sanitized liveness trace — SHA-256 `2de704a2c22674e5591c36456d3ba8e905623aa43d5f1ccaa8b8ecc39ee53d41`, 337,860 bytes.
- [ ] Native desktop PNG — SHA-256 `b624866d61381b3c8d4d4eff41c477fecf5185c67b91526457e5257ad7891c2b`, 222,127 bytes.
- [ ] Verify each attachment hash and size immediately before upload.
- [ ] Confirm that the PNG is attached byte-exactly without re-export, recompression, or enhancement.

## Exclusions

- [ ] Do not attach the internal observer executable in the first submission.
- [ ] Do not attach the superseded lower-quality screenshot.
- [ ] Do not attach unrelated logs or additional diagnostics unless OpenAI requests them.

## Privacy and accuracy review

- [ ] Confirm the derived text contains no credential values, session data, private account details, local usernames, or local absolute paths.
- [ ] Confirm the trace and liveness files are the already-sanitized EvidenceStore objects listed above.
- [ ] Confirm the screenshot is described only as Host-visible UI evidence, not as independent proof of CASE_D runtime conditions.
- [ ] Confirm issue #26 is described as related public context, not as the proven root cause.
- [ ] Confirm the packet does not state that a response was dropped or that Auth0 or the tunnel client is broken.

## Final gate

- [ ] Independent read-only review result: ______________________________
- [ ] Owner has reviewed the private identifiers and attachment list.
- [ ] Owner explicitly authorizes submission.

Current state: no OpenAI submission has been performed by this task.
