# Rotation API authentication and bridge mapping plan

## Goal and feasibility

Connect the future rotation client to Duplicati through a specified bridge
IP while retaining the original HTTPS name for certificate verification,
SNI and the HTTP Host header. Python's HTTPS connection hooks and TLS
context support this without a proxy or DNS change.

The owner selected refresh-token authentication rather than a long-lived
access token. Duplicati 2.4.1.2's
[authentication endpoint](https://github.com/duplicati/duplicati/blob/v2.4.1.2_stable_2026-11-30/Duplicati/WebserverCore/Endpoints/V1/Auth.cs)
issues a refresh cookie and nonce on password login and rotates both on
refresh. A protected, durable credential file and a per-file lock are
therefore needed. The owner selected manual interactive re-login if an
interrupted refresh leaves the server and client out of sync; the password
must not be stored.

## Work and acceptance gates

1. Implement explicit IP mapping without disabling certificate validation,
   redirects or the original HTTPS identity. Reject invalid mappings.
2. Provide interactive initial login and refresh-token rotation compatible
   with the deployed server's cookie and nonce protocol. Protect credentials
   and serialize processes; atomically persist a pending marker before each
   refresh and the replacement credentials before using the access token.
   Never automatically reuse a token after an uncertain refresh.
3. Test locally with a synthetic HTTPS server, including mapped name and SNI,
   certificate and hostname rejection, login, repeated refresh, persistence,
   concurrent access, interruptions, invalid responses and the existing
   pause safety checks. Do not send real secrets to tests.
4. Document provisioning, recovery, permissions, credential lifetime and
   limitations. Live credentials, host writes, service actions and
   deployment require separate approval; verify with the real server only
   after obtaining it.

The client and interactive provisioning were tested against a synthetic TLS
server. On 2026-12-13 the owner provisioned the public CA and logged in
interactively on `host-node1`; two authenticated status calls succeeded via
the mapped bridge with verified TLS and refresh-token rotation. Live
pause/resume and rotation workflow testing remain outstanding.

See the [authentication design](../design/rotation-api-authentication.md)
and the [rotation plan](external-disk-rotation.md). The rotation service
remains unimplemented.
