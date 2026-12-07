# GTR Auth profile candidate — not deployed

The existing shared bootstrap remains quarantined by default. This opt-in
compiler targets only the exact planned Nissan GTR UUID, database and hostname.
It models the canonical SQL signup hook, production web/mobile redirect list,
phone/email confirmations, Google OAuth and the current iOS native Apple flow.
The older customer OAuth guide conflicts with the actual iOS Apple implementation;
the current implementation is the basis for preserving that feature.

The pure Python interface returns staged Auth environment, gateway text,
project-specific signup-hook grants, matching per-function hook configuration
and an explicitly non-production receipt. It must not be used as an installer.
The caller must bind the existing project credentials and complete reviewed
gateway bytes; private input/custody integration is not yet complete. No actual
provider credentials have been enrolled or used in this work. A syntactically
valid provider value is not evidence of provider ownership or acceptance.

Native gateway rehearsal uses a loopback echo backend, not GoTrue. It verifies
route boundaries, key admission, method restrictions and callback forwarding.
The existing ARM64 CI fixture is extended to run this test separately without
changing the existing native Auth/REST acceptance denominator. Actual pinned
GoTrue startup, signup hook execution, email/phone confirmation, provider tokens,
redirect/nonce/PKCE behavior, callback header isolation, complete composed
shared gateway, and public TLS still require independent verification. Keep
production signup and browser callbacks closed until those gates are satisfied.

The separate native GoTrue hook fixture uses the exact signup-hook SQL extracted
from application candidate 51dd1caa (full SQL SHA-256
0eac04fa468b68cbb08b99521ee5b72b94947ed66435a909de368f65b181b753).
It extends, rather than replaces, the original 112-check isolation and 18-check
Nginx rehearsals. The fixture runs with no external network and synthetic
provider inputs, and exercises actual public signup refusal, untrusted metadata,
authorized provisioning, password login and RLS isolation. It does not qualify
live OAuth tokens, notifications, first-use activation or production admission.
