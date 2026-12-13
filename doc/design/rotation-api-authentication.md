# Rotation API authentication and bridge mapping

The owner selected a refresh token and manual interactive recovery after an
uncertain refresh; the login password is never persisted. The
[plan](../plans/rotation-api-authentication.md) records feasibility and
validation.

The HTTPS origin supplies the certificate identity, SNI, HTTP Host and
cookie port. An optional literal connection IP changes only the TCP
destination. HTTPS verification and a trusted CA remain mandatory; proxies
and redirects are disabled.

Duplicati 2.4.1.2 rotates the refresh token and its nonce on every refresh.
Store the token and nonce together in a root-owned private credential file
under a root-owned private directory; bind the stored credentials to the
configured HTTPS origin. A separate lock file serializes all users of that
credential file. Durably create a separate pending marker and replace the
credentials with pending state before requesting a refresh. Atomically and
durably store the returned token and nonce, then remove the marker before
using the access token. A pending marker, malformed response, failed write
or ambiguous network error requires interactive re-login; never retry the
old token automatically. This deliberately trades availability for avoiding
token replay and token-family revocation.

Each login creates a powerful credential for the Duplicati server. Protect
the public CA against unauthorized replacement too. Duplicati's default
long-lived refresh-token lifetime is 30 days of inactivity; expiration,
credential revocation or password changes can also require re-login.
The API client remains separate from the unfinished rotation workflow.
