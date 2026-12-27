# t3-direct

Serves this host's T3 Code server (`127.0.0.1:3773`) over https with a public certificate, so
other machines have a second route to it when the central reverse proxy is down. Requests from
outside private address ranges get a 403.

## Setup

1. Pick a name such as `worker1-direct.example.org`. Local DNS resolves it to this host; public
   DNS resolves it to the central proxy.
2. Have the central proxy forward `http://<name>/.well-known/acme-challenge/*` to port 80 here.
   Certificates renew through that path, well before they expire.
3. On this host. The restart is needed: the package starts its own default page on install.

   ```sh
   arcus on -y t3-direct
   echo 'T3_DIRECT_HOST=<name>' | sudo tee /etc/caddy/t3-direct.env
   sudo systemctl restart caddy
   ```

4. Link with both addresses: `t3 environment link https://<main name> --url https://<name>`.

Enable it per host, not in a profile: a host without a name would keep the package's default page,
and `t3-agents-sync` skips its whole plan while root steps wait.

After an apply that changes the Caddyfile, run `sudo systemctl reload caddy`. The package's own
`/etc/caddy/Caddyfile` is not used.
