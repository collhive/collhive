# Intranet documents (Python)

An example service: **HTTP with a per-user sign-in**, written in Python with the standard library only.

- **Tools:** `whoami` (which employee the intranet sees) and `get_document(name)`.
- **Auth:** a per-user static credential, scheme `basic`. Each employee stores `username:password` under Connected Integrations; `context.credential.basic()` gives the pair.
- **Use `https://`.** HTTP Basic sends the password in the clear, so a real intranet must be reached over TLS (the example uses `https://intranet.example.com:8443`). CollHive's own end-to-end test reaches a throwaway test server over plain `http://` on a LAN address, because it has no certificate; that is the only reason the test rewrites the scheme. Do not copy that.
- **No redirects with the password.** The `Authorization` header is added with `add_unredirected_header`, so it goes to the first URL only. urllib otherwise copies ordinary headers onto a redirect, to another allowlisted host too.
- **Allowlist:** one entry, `intranet.example.com:8443`. Change it, and `BASE_URL` in `service.py`, to your own intranet. Anything else the code connects to is refused by the egress proxy.
- **Packages:** none.
- **Errors:** a 401 raises `CredentialRejected` (the platform stops retrying the credential and asks the employee to replace it); a 404 raises `ToolError` (the model sees the message, fenced as untrusted). Any other HTTP status, a network failure, a connection closed mid-answer and an answer that is not JSON are `ToolError`s too, so none of them shows up as a crash.

A test fixture of CollHive's own (`backend/tests/integration/test_service_e2e_docker.py` runs it against a real HTTP server through the real egress proxy). It is written to be copied.
