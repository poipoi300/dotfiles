# t3-direct

Serves this host's T3 Code server (`127.0.0.1:3773`) over https with a certificate from a private
ACME CA, so other machines reach it directly, without the central reverse proxy or the internet.
Caddy renews the certificate itself. Requests from outside private address ranges get a 403.

## Setup

1. Run an ACME CA on the local network (Caddy's `acme_server` works) whose root has a name
   constraint for the local domain, and give this host a local DNS name under it. Use a domain
   nobody can register, such as `.internal`: devices roam onto networks with other DNS.
2. On this host. The restart is needed: the package may start its own default page on install.

   ```sh
   arcus on -y t3-direct
   printf '%s\n' 'T3_DIRECT_HOST=<name>' 'T3_DIRECT_ACME_DIR=https://<ca>/acme/<id>/directory' |
     sudo tee /etc/caddy/t3-direct.env
   sudo install -D -m 644 root.crt /etc/caddy/t3-direct/root.crt
   sudo systemctl daemon-reload && sudo systemctl restart caddy
   ```

3. On every machine that links here, put the CA certificate at `~/.config/t3-mesh-ca/root.crt` and
   restart T3 Code (`systemctl --user daemon-reload` first). `t3code.service` gets `NODE_EXTRA_CA_CERTS` from this module; elsewhere, export
   it from the login shell.
4. Link with both addresses: `t3 environment link https://<name> --url https://<proxied name>`.

Enable it per host, not in a profile: a host without a name would keep the package's default page,
and `t3-agents-sync` skips its whole plan while root steps wait.

After an apply that changes the Caddyfile, run `sudo systemctl reload caddy`. The package's own
`/etc/caddy/Caddyfile` is not used.
