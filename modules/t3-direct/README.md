# t3-direct

Serves this host's T3 Code server (`127.0.0.1:3773`) over https with a certificate from a private
CA, so other machines have a second route to it that needs neither the central reverse proxy nor
the internet. Requests from outside private address ranges get a 403.

## Setup

1. Pick a local DNS name for the host and issue its certificate from the private CA. The CA should
   carry a name constraint for the local domain, and its key should stay on one machine.
2. On this host. The restart is needed: the package may start its own default page on install.

   ```sh
   arcus on -y t3-direct
   echo 'T3_DIRECT_HOST=<name>' | sudo tee /etc/caddy/t3-direct.env
   sudo install -d /etc/caddy/t3-direct
   sudo install -m 644 cert.pem /etc/caddy/t3-direct/cert.pem
   sudo install -m 640 -g caddy key.pem /etc/caddy/t3-direct/key.pem
   sudo systemctl daemon-reload && sudo systemctl restart caddy
   ```

3. On every machine that links here, put the CA certificate at `~/.config/t3-mesh-ca/root.crt` and
   restart T3 Code (`systemctl --user daemon-reload` first). `t3code.service` gets `NODE_EXTRA_CA_CERTS` from this module; elsewhere, export
   it from the login shell.
4. Link with both addresses: `t3 environment link https://<main name> --url https://<name>`.

Enable it per host, not in a profile: a host without a name would keep the package's default page,
and `t3-agents-sync` skips its whole plan while root steps wait.

After an apply that changes the Caddyfile, run `sudo systemctl reload caddy`. The package's own
`/etc/caddy/Caddyfile` is not used.
