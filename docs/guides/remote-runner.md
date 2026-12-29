# Adding a remote sandbox runner

A **sandbox runner** is the part of CollHive that starts the containers ("sandboxes") where environments and services run. By default it runs next to CollHive, on the same host, as the `sandbox-runner` service of the `environments` compose profile. This guide adds a second runner on **another machine**: a cloud VM or any Linux server you control. It then moves an environment or a service onto it.

You need no deep knowledge of Docker or of any cloud. Every command below can be copied as written, after you replace the values in `<angle brackets>`.

Related reading: the production reference for the runner is [DEPLOYMENT.md, "Execution environments"](../../DEPLOYMENT.md#execution-environments-the-sandbox-runner-optional). The design is [ARCHITECTURE.md, "Several sandbox runners"](../../ARCHITECTURE.md#several-sandbox-runners-decisions-2026-11-04-migration-0185). How the other CollHive processes scale is in [Scaling CollHive](scaling.md).

## When you want one

- **Isolation.** Environments can run untrusted code and reach the internet. On a separate machine, a sandbox escape lands on a host with nothing valuable on it: no database, no keys, no CollHive. Keep it that way: don't attach a cloud IAM role or instance profile to it.
- **Capacity.** By default every sandbox takes 1 CPU and 2 GiB of memory. A second machine runs more of them at once.
- **A GPU.** An environment can ask for a GPU, and only a runner dedicated to GPU sandboxes hands one out; see [A GPU runner](#a-gpu-runner).
- **A big machine for heavy work**, such as a Blender rendering workspace. Each runner has a **sandbox size**: a default and a maximum for CPUs, memory and work space (`/work`), set in its panel under Admin → System → Sandbox runners. Raise the maximum on a big host, then give the heavy environment a bigger **Size** (its environment page) or a service more **CPUs** (its Settings tab). Once the runner has been checked, the panel shows the host's real CPUs and memory and warns when a maximum exceeds them. A record never runs smaller than it asks: moving it to a runner too small for it is refused, naming the numbers.

CollHive never moves work between runners by itself. Each environment and each service chooses one runner under **Runs on**. If that runner is down, its calls fail with a message naming the runner.

## How it fits together

```mermaid
graph LR
    subgraph "CollHive host"
        M[backend, chat runners, workers]
    end
    subgraph "Runner host (this guide)"
        R[sandbox-runner<br/>port 8100, TLS]
        P[egress-proxy]
        S1[sandbox]
        S2[sandbox]
        D[(Docker)]
    end
    M -- "HTTPS + token" --> R
    R --> D
    D --- S1
    D --- S2
    S1 -. "internet, only if allowed" .-> P
    P --> I((Internet))
```

- CollHive calls the runner over **HTTPS** on port 8100, with a **token** in every request.
- The runner is the only container on that host with the Docker socket. It has no database and holds no CollHive keys.
- The **egress proxy** is the only way out to the internet for a sandbox whose environment has "Internet access". Each runner needs its own, on the same Docker daemon, because the runner attaches the proxy to each sandbox's private network.
- The runner never calls CollHive. All traffic starts on the CollHive side.

## What you need

**The runner host:**
- Linux with a recent Docker Engine and the Docker Compose plugin. **Docker Engine 26.0 or newer** is required for sandboxes with internet access; older engines still run offline sandboxes. The cloud-init script below installs a current one.
- `linux/amd64` or `linux/arm64`. The CollHive images are built for both.
- CPU and memory for the sandboxes you expect: each environment sandbox running at once takes its size (1 CPU and 2 GiB unless you raise it), plus each warm service container's memory and CPUs.
- Disk for images. Every environment and service image is built on the runner that runs it. Plan **at least 50 GiB**; heavy images such as Blender need more. (This figure is a suggestion, not a measured requirement.)
- **Inbound:** TCP port 8100 from the CollHive host(s) only. Use your cloud's firewall (an AWS *security group*, for example). Do not rely on a firewall on the host itself, such as `ufw`: Docker publishes ports through its own firewall rules, which bypass it.
- **Outbound:** the internet. The host pulls the CollHive image from GitHub's registry, base images and packages during image builds, and the egress proxy needs it for sandboxes with internet access (ports 80 and 443 only).

**From your CollHive install:**
- The exact backend image and version CollHive runs. On the CollHive host, run `grep -A1 '^  backend:' docker-compose.yml` and copy the `image:` value, for example `ghcr.io/collhive/collhive-backend:<version>`. Admin → Overview also shows the version. **The runner must run the same image and version as CollHive.**
- The public IP address that CollHive's calls come from. On the CollHive host: `curl -s https://checkip.amazonaws.com`. **Every CollHive process may call a runner**: the backend, the chat runners and any split-out worker. On one host they share this address; if you run them on several hosts, allow each one.

Built CollHive from source instead of using a release? Then the image is `collhive-backend:local` and no registry holds it. Copy it to the runner host with `docker save collhive-backend:local | ssh <runner-host> docker load`, and use `image: collhive-backend:local` below. A source-built image is for one CPU architecture only, so the runner host needs the same architecture as the machine that built it.

## Step 1: Choose the runner's address

CollHive reaches the runner at `https://<address>:8100`. The address is either:
- **A fixed IP address.** On AWS, allocate an *Elastic IP* and attach it to the instance, so the address survives a stop and start. If CollHive runs in the same private network (the same AWS VPC, say), you can use the runner's private IP instead.
- **A DNS name** that points at that IP, such as `runner.example.com`.

The certificate in step 2 is made for this exact address. If the address changes, you need a new certificate. And when you then edit the runner's **Address** in CollHive to another host, CollHive clears the stored token (a token is never sent to a different host): enter the token again in the same edit.

## Step 2: Make a TLS certificate

The runner serves HTTPS itself. CollHive always checks its certificate. Choose one option.

### Option A: a small private CA (recommended)

Best when only CollHive talks to the runner, which is the normal case. You create your own certificate authority (CA), sign the runner's certificate with it, and paste the CA certificate into CollHive. It works with a bare IP address and needs no inbound port other than 8100.

Run these on your own computer or on the CollHive host, not on the runner host. They need **OpenSSL 3.0 or newer** (`openssl version`; on a Mac: `brew install openssl@3`). CollHive checks certificates strictly, and older OpenSSL and LibreSSL versions make certificates it refuses.

```bash
mkdir -p ~/collhive-runner-ca && cd ~/collhive-runner-ca

# The runner's address from step 1. Use ONE of the two SAN lines:
RUNNER_NAME=<203.0.113.10>
SAN="IP:$RUNNER_NAME"             # the address is an IP
# SAN="DNS:$RUNNER_NAME"          # the address is a DNS name

# 1. The CA: a key and a certificate, valid 10 years. Do this once.
openssl req -x509 -newkey rsa:4096 -sha256 -days 3650 -nodes \
  -keyout ca.key -out ca.crt -subj "/CN=CollHive sandbox runner CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"

# 2. The runner's key and a certificate signed by the CA, valid 825 days.
openssl req -newkey rsa:2048 -sha256 -nodes \
  -keyout server.key -out server.csr -subj "/CN=$RUNNER_NAME"
cat > server.ext <<EOF
subjectAltName=$SAN
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
EOF
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days 825 -sha256 -extfile server.ext -out server.crt

# 3. Check it.
openssl verify -CAfile ca.crt server.crt
openssl x509 -in server.crt -noout -ext subjectAltName -enddate
```

You now have:

| File | Where it goes |
|---|---|
| `server.crt`, `server.key` | The runner host, in `certs/` (step 4). |
| `ca.crt` | CollHive: pasted into **TLS certificate authority** (step 5). It is public. |
| `ca.key` | **Nowhere.** Keep it offline; you need it only to sign the next certificate. Never paste it into CollHive (CollHive refuses a private key there anyway). |

The certificate expires after 825 days (`-enddate` above prints when). Make a new `server.key` and `server.crt` before then (step 2 again, with the same CA), copy them to the runner host, and restart the runner (`docker compose restart sandbox-runner`). CollHive needs no change as long as the CA is the same.

### Option B: a public certificate for a DNS name

Use this if you already have a certificate for the runner's DNS name, or want one from Let's Encrypt. CollHive then needs no CA: leave **TLS certificate authority** empty and it trusts the certificate like a browser would.

- Put the **full chain** (your certificate followed by the intermediate certificates) in `certs/server.crt`, and the key in `certs/server.key`. A certificate without its chain fails CollHive's check.
- **Let's Encrypt** needs the DNS name to point at the runner host and **port 80 open to the whole internet** while it issues and renews the certificate, which is wider than "CollHive only". On Debian or Ubuntu, on the runner host:

  ```bash
  sudo apt-get install -y certbot
  sudo certbot certonly --standalone -n --agree-tos -m <you@example.com> -d <runner.example.com>
  sudo mkdir -p /opt/collhive-runner/certs
  sudo install -o 10001 -g 10001 -m 644 /etc/letsencrypt/live/<runner.example.com>/fullchain.pem /opt/collhive-runner/certs/server.crt
  sudo install -o 10001 -g 10001 -m 600 /etc/letsencrypt/live/<runner.example.com>/privkey.pem /opt/collhive-runner/certs/server.key
  ```

  The runner reads its certificate only when it starts, so add a renewal hook that copies the new files and restarts it:

  ```bash
  sudo tee /etc/letsencrypt/renewal-hooks/deploy/collhive-runner.sh > /dev/null <<'EOF'
  #!/bin/sh
  set -e
  install -o 10001 -g 10001 -m 644 "$RENEWED_LINEAGE/fullchain.pem" /opt/collhive-runner/certs/server.crt
  install -o 10001 -g 10001 -m 600 "$RENEWED_LINEAGE/privkey.pem" /opt/collhive-runner/certs/server.key
  cd /opt/collhive-runner && docker compose restart sandbox-runner
  EOF
  sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/collhive-runner.sh
  ```

## Step 3: Make the access token

The token is a shared secret. The runner refuses every request without it.

```bash
openssl rand -hex 32
```

It goes in two places:
- on the runner host, as `SANDBOX_RUNNER_TOKEN` in `/opt/collhive-runner/.env` (step 4);
- in CollHive, as the runner's **Access token** (step 5).

Use a new token for each runner. Do not reuse the token of the runner on the CollHive host.

## Step 4: Set up the runner host

Everything lives in one directory, `/opt/collhive-runner`:

```
/opt/collhive-runner/
├── docker-compose.yml
├── .env
└── certs/
    ├── server.crt
    └── server.key
```

Prefer to do all of this automatically when the VM is created? Skip to [Setting up with cloud-init](#setting-up-with-cloud-init) and come back for step 5.

**1. Install Docker** (if it isn't already). Docker's own install script works on the common distributions (Ubuntu, Debian, Fedora, RHEL and others):

```bash
curl -fsSL https://get.docker.com | sudo sh
docker --version          # 26.0 or newer for sandboxes with internet access
sudo docker compose version
```

Or install it from Docker's apt/dnf repository ([docs.docker.com/engine/install](https://docs.docker.com/engine/install/)), which Docker recommends for production.

**2. Create the directory:**

```bash
sudo mkdir -p /opt/collhive-runner/certs
```

**3. Write `/opt/collhive-runner/docker-compose.yml`.** It is the `sandbox-runner` and `egress-proxy` services of CollHive's own `docker-compose.prod.yml`, with three differences: the runner publishes its port (8100) and serves TLS, it reads its certificate from `certs/`, and nothing depends on a `backend` service. **Replace both `image:` lines** with the image from "What you need".

```yaml
# CollHive remote sandbox runner: the sandbox runner and its own egress proxy.
# Derived from docker-compose.prod.yml (the `environments` profile).
services:
  sandbox-runner:
    image: ghcr.io/collhive/collhive-backend:<version>   # EXACTLY CollHive's backend image
    restart: unless-stopped
    command: ["python", "-m", "backend.sandbox_runner"]
    environment:
      PROCESS_ROLE: sandbox-runner
      ENVIRONMENT: production
      SANDBOX_RUNNER_TOKEN: ${SANDBOX_RUNNER_TOKEN:?Set SANDBOX_RUNNER_TOKEN in .env}
      SANDBOX_RUNNER_BIND: 0.0.0.0:8100
      # TLS: paths inside this container (./certs is mounted on /certs below).
      SANDBOX_RUNNER_TLS_CERT: /certs/server.crt
      SANDBOX_RUNNER_TLS_KEY: /certs/server.key
      LOG_LEVEL: INFO
      ENVIRONMENT_RUNTIME: runc
      # The egress proxy below, found by its container name and label.
      EGRESS_PROXY_CONTAINER: collhive-egress-proxy
      EGRESS_PROXY_BIND: 0.0.0.0:3128
      # GPUs this runner may hand to sandboxes ("A GPU runner" below). Empty = none.
      SANDBOX_RUNNER_GPUS: ${SANDBOX_RUNNER_GPUS:-}
    # The runner runs as the image's user 10001; the Docker socket belongs to
    # the host's `docker` group, added here by number (DOCKER_GID in .env).
    group_add:
      - "${DOCKER_GID:?Set DOCKER_GID in .env}"
    ports:
      - "8100:8100"
    healthcheck:
      test: ["CMD", "python", "-c", "import os,ssl,json,urllib.request,sys; h,_,port=(os.environ.get('SANDBOX_RUNNER_BIND') or '0.0.0.0:8100').rpartition(':'); h=h.strip('[]'); h='127.0.0.1' if h in ('', '0.0.0.0', '::') else h; h='['+h+']' if ':' in h else h; tls=bool(os.environ.get('SANDBOX_RUNNER_TLS_CERT')); req=urllib.request.Request(('https' if tls else 'http')+'://'+h+':'+port+'/healthz', headers={'Authorization':'Bearer '+os.environ.get('SANDBOX_RUNNER_TOKEN','')}); sys.exit(0 if json.load(urllib.request.urlopen(req, timeout=3, context=ssl._create_unverified_context() if tls else None))['status'] == 'ok' else 1)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 20s
    volumes:
      - runner_logs:/app/backend/logs
      # The runner writes each sandbox network's egress rule here; the proxy reads it.
      - egress_rules:/run/collhive-egress
      # The proxy's report of refused hosts: the proxy writes it, the runner reads it.
      - egress_reports:/run/collhive-egress-reports:ro
      # The Docker socket: mounted here and nowhere else.
      - /var/run/docker.sock:/var/run/docker.sock
      - ./certs:/certs:ro

  egress-proxy:
    image: ghcr.io/collhive/collhive-backend:<version>   # the same image
    restart: unless-stopped
    container_name: collhive-egress-proxy
    labels:
      collhive.egress_proxy: "true"
    command: ["python", "-m", "backend.egress_proxy"]
    environment:
      PROCESS_ROLE: egress-proxy
      EGRESS_PROXY_BIND: 0.0.0.0:3128
      LOG_LEVEL: INFO
    read_only: true
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    networks:
      - egress
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    healthcheck:
      test: ["CMD", "python", "-c", "import os,socket; p=(os.environ.get('EGRESS_PROXY_BIND') or '0.0.0.0:3128').rpartition(':')[2]; socket.create_connection(('127.0.0.1', int(p)), 3).close()"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 10s
    volumes:
      - runner_logs:/app/backend/logs
      - egress_rules:/run/collhive-egress:ro
      - egress_reports:/run/collhive-egress-reports

# Small fixed subnets, as on the CollHive host, so Docker does not take a /16
# that could shadow a network this host must reach. Change them only if they
# collide with one.
networks:
  default:
    ipam:
      config:
        - subnet: 172.31.255.192/26
  egress:
    ipam:
      config:
        - subnet: 172.31.255.128/26

volumes:
  runner_logs:
  egress_rules:
  egress_reports:
```

**4. Write `/opt/collhive-runner/.env`** with the token from step 3 and the host's `docker` group id:

```bash
cd /opt/collhive-runner
echo "SANDBOX_RUNNER_TOKEN=<the token from step 3>" | sudo tee .env > /dev/null
echo "DOCKER_GID=$(getent group docker | cut -d: -f3)" | sudo tee -a .env > /dev/null
sudo chmod 600 .env
```

**5. Copy the certificate and key** from step 2 to your home directory on the runner host, then install them for the container's user, 10001. The runner refuses to start if it cannot read them. From the computer that holds them:

```bash
scp server.crt server.key <user>@<address>:~/
```

Then on the runner host:

```bash
sudo install -o 10001 -g 10001 -m 644 ~/server.crt /opt/collhive-runner/certs/server.crt
sudo install -o 10001 -g 10001 -m 600 ~/server.key /opt/collhive-runner/certs/server.key
rm ~/server.key
```

**6. Pull the image and start it** (the images are public, so no registry login is needed):

```bash
cd /opt/collhive-runner
sudo docker compose pull
sudo docker compose up -d
sudo docker compose ps          # both services "healthy" after about a minute
```

**7. Check it from the CollHive host.** Copy `ca.crt` there (Option A only), then:

```bash
curl --cacert ca.crt -H "Authorization: Bearer <the token>" https://<address>:8100/healthz
```

The answer is `{"status":"ok","docker":"reachable","runner_id":"default"}`. With a public certificate (Option B), leave out `--cacert ca.crt`. `"degraded"` means the runner is up but cannot reach Docker (see Troubleshooting). `{"detail": "unauthorized"}` means the token is wrong.

### Optional runner settings

The file above sets what a remote runner needs. These variables keep their defaults unless you add them to the `sandbox-runner` service's `environment:`; they mean the same as on the CollHive host ([DEPLOYMENT.md](../../DEPLOYMENT.md#execution-environments-the-sandbox-runner-optional)):

| Variable | Default | When to change it |
|---|---|---|
| `ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES` | `1048576` | The most output one sandbox command may produce. |
| `ENVIRONMENT_SANDBOX_NETWORK_POOL` | `10.213.0.0/16` | Only if it collides with a network the host must reach. |
| `SANDBOX_RUNNER_ID` | `default` | Only when two runners share one Docker daemon. Leave it unset here, and never change it on a running runner. |

Leave `ENVIRONMENT_RUNTIME` at `runc`: gVisor (`runsc`) is not yet supported.

## Setting up with cloud-init

Most clouds can run a setup script the first time a VM boots. The script below is in the standard **cloud-init** format. It installs Docker, writes the compose file, the `.env` file and the certificate, and starts the runner. It works on any cloud whose Linux images include cloud-init (the official Ubuntu and Debian images do), and on a plain VM booted with a cloud-init seed.

> **Not yet tested end to end on a real cloud.** The commands inside it are the ones from step 4. If it fails, the log on the VM is `/var/log/cloud-init-output.log`, and you can finish by hand from step 4.

Before you paste it, replace:
- `ghcr.io/collhive/collhive-backend:<version>` (twice): CollHive's backend image, with `<version>` the CollHive version (`collhive-backend:local` for a source build);
- `<the token from step 3>`;
- the two PEM blocks: the contents of `server.crt` and `server.key` from step 2, **indented by 6 spaces** like the placeholder lines;

```yaml
#cloud-config
# CollHive remote sandbox runner: installs Docker, writes the runner's files and
# starts sandbox-runner + egress-proxy. See docs/guides/remote-runner.md.
package_update: true
packages:
  - ca-certificates
  - curl

write_files:
  - path: /opt/collhive-runner/docker-compose.yml
    permissions: "0644"
    content: |
      services:
        sandbox-runner:
          image: ghcr.io/collhive/collhive-backend:<version>
          restart: unless-stopped
          command: ["python", "-m", "backend.sandbox_runner"]
          environment:
            PROCESS_ROLE: sandbox-runner
            ENVIRONMENT: production
            SANDBOX_RUNNER_TOKEN: ${SANDBOX_RUNNER_TOKEN:?Set SANDBOX_RUNNER_TOKEN in .env}
            SANDBOX_RUNNER_BIND: 0.0.0.0:8100
            SANDBOX_RUNNER_TLS_CERT: /certs/server.crt
            SANDBOX_RUNNER_TLS_KEY: /certs/server.key
            LOG_LEVEL: INFO
            ENVIRONMENT_RUNTIME: runc
            EGRESS_PROXY_CONTAINER: collhive-egress-proxy
            EGRESS_PROXY_BIND: 0.0.0.0:3128
            # GPUs this runner may hand to sandboxes ("A GPU runner" below). Empty = none.
            SANDBOX_RUNNER_GPUS: ${SANDBOX_RUNNER_GPUS:-}
          group_add:
            - "${DOCKER_GID:?Set DOCKER_GID in .env}"
          ports:
            - "8100:8100"
          healthcheck:
            test: ["CMD", "python", "-c", "import os,ssl,json,urllib.request,sys; h,_,port=(os.environ.get('SANDBOX_RUNNER_BIND') or '0.0.0.0:8100').rpartition(':'); h=h.strip('[]'); h='127.0.0.1' if h in ('', '0.0.0.0', '::') else h; h='['+h+']' if ':' in h else h; tls=bool(os.environ.get('SANDBOX_RUNNER_TLS_CERT')); req=urllib.request.Request(('https' if tls else 'http')+'://'+h+':'+port+'/healthz', headers={'Authorization':'Bearer '+os.environ.get('SANDBOX_RUNNER_TOKEN','')}); sys.exit(0 if json.load(urllib.request.urlopen(req, timeout=3, context=ssl._create_unverified_context() if tls else None))['status'] == 'ok' else 1)"]
            interval: 30s
            timeout: 5s
            retries: 3
            start_period: 20s
          volumes:
            - runner_logs:/app/backend/logs
            - egress_rules:/run/collhive-egress
            - egress_reports:/run/collhive-egress-reports:ro
            - /var/run/docker.sock:/var/run/docker.sock
            - ./certs:/certs:ro
        egress-proxy:
          image: ghcr.io/collhive/collhive-backend:<version>
          restart: unless-stopped
          container_name: collhive-egress-proxy
          labels:
            collhive.egress_proxy: "true"
          command: ["python", "-m", "backend.egress_proxy"]
          environment:
            PROCESS_ROLE: egress-proxy
            EGRESS_PROXY_BIND: 0.0.0.0:3128
            LOG_LEVEL: INFO
          read_only: true
          cap_drop:
            - ALL
          security_opt:
            - no-new-privileges:true
          networks:
            - egress
          logging:
            driver: json-file
            options:
              max-size: "10m"
              max-file: "3"
          healthcheck:
            test: ["CMD", "python", "-c", "import os,socket; p=(os.environ.get('EGRESS_PROXY_BIND') or '0.0.0.0:3128').rpartition(':')[2]; socket.create_connection(('127.0.0.1', int(p)), 3).close()"]
            interval: 30s
            timeout: 5s
            retries: 3
            start_period: 10s
          volumes:
            - runner_logs:/app/backend/logs
            - egress_rules:/run/collhive-egress:ro
            - egress_reports:/run/collhive-egress-reports
      networks:
        default:
          ipam:
            config:
              - subnet: 172.31.255.192/26
        egress:
          ipam:
            config:
              - subnet: 172.31.255.128/26
      volumes:
        runner_logs:
        egress_rules:
        egress_reports:

  - path: /opt/collhive-runner/.env
    permissions: "0600"
    content: |
      SANDBOX_RUNNER_TOKEN=<the token from step 3>

  # Option A (or a certificate you already have): the runner's certificate and key.
  # For Let's Encrypt instead, delete these two entries and uncomment the
  # Option B lines under runcmd.
  - path: /opt/collhive-runner/certs/server.crt
    permissions: "0644"
    content: |
      -----BEGIN CERTIFICATE-----
      PASTE server.crt HERE, EACH LINE INDENTED BY 6 SPACES
      -----END CERTIFICATE-----
  - path: /opt/collhive-runner/certs/server.key
    permissions: "0600"
    content: |
      -----BEGIN PRIVATE KEY-----
      PASTE server.key HERE, EACH LINE INDENTED BY 6 SPACES
      -----END PRIVATE KEY-----

runcmd:
  - [sh, -c, "curl -fsSL https://get.docker.com | sh"]
  - [sh, -c, "echo DOCKER_GID=$(getent group docker | cut -d: -f3) >> /opt/collhive-runner/.env"]
  # Option B (Let's Encrypt; the DNS name must already point here, port 80 open):
  # - [sh, -c, "apt-get install -y certbot"]
  # - [sh, -c, "certbot certonly --standalone -n --agree-tos -m <you@example.com> -d <runner.example.com>"]
  # - [sh, -c, "mkdir -p /opt/collhive-runner/certs && install -m 644 /etc/letsencrypt/live/<runner.example.com>/fullchain.pem /opt/collhive-runner/certs/server.crt && install -m 600 /etc/letsencrypt/live/<runner.example.com>/privkey.pem /opt/collhive-runner/certs/server.key"]
  #   ...and add the renewal hook from the guide's Option B afterwards.
  - [sh, -c, "chown -R 10001:10001 /opt/collhive-runner/certs"]
  - [sh, -c, "cd /opt/collhive-runner && docker compose pull && docker compose up -d"]
```

When the VM is up, check it from the CollHive host (step 4, item 7), then continue with step 5.

**Secrets in user data.** The script carries the token and the TLS key. Clouds keep user data readable through the VM's metadata service. Two habits limit that:
- On AWS, require IMDSv2 with a **metadata response hop limit of 1**, so containers on the VM (an image build, for example) cannot reach the metadata service. Sandboxes themselves cannot reach it: the egress proxy refuses cloud metadata addresses.
- Rotate the runner's token once the runner works (see "Rotating the token").

### On AWS (EC2)

1. **Elastic IP.** EC2 → Elastic IPs → *Allocate Elastic IP address*. Note the address: it is the runner's address for the certificate (step 2).
2. **Security group.** EC2 → Security Groups → *Create security group*, in the same VPC as the instance. Inbound rules:
   - *Custom TCP*, port **8100**, source **`<CollHive's IP>/32`** (from "What you need"). If CollHive runs in the same VPC, choose CollHive's own security group as the source instead and use the runner's private IP as its address.
   - *SSH*, port 22, source *My IP*, so you can log in to look at logs.
   - Option B (Let's Encrypt) only: *HTTP*, port 80, source `0.0.0.0/0`.

   Leave the outbound rules at "all traffic".
3. **Launch the instance.** EC2 → Instances → *Launch instances*:
   - Image: *Ubuntu Server 24.04 LTS* (x86 or Arm).
   - Instance type: sized for the work (see "What you need").
   - Key pair: one you have, for SSH.
   - Network settings: *Select existing security group*, the one from item 2.
   - Storage: 50 GiB or more, gp3.
   - Advanced details: *Metadata version*: V2 only (token required); *Metadata response hop limit*: 1. Paste the script into **User data**. User data is limited to 16 KB, which the script fits with an RSA-2048 key.
4. **Attach the Elastic IP** to the instance: Elastic IPs → select it → *Associate Elastic IP address*.
5. After a few minutes, check it from the CollHive host (step 4, item 7). To watch it work: `ssh ubuntu@<address>`, then `sudo tail -f /var/log/cloud-init-output.log`.

### On other clouds and plain VMs

Paste the same script where your provider takes cloud-init user data, and open port 8100 to CollHive only in its firewall:

| Provider | Where the script goes | Firewall |
|---|---|---|
| Google Cloud | Instance → Metadata → key `user-data` (Ubuntu images) | VPC firewall rule |
| Microsoft Azure | Create VM → Advanced → *Custom data* | Network security group |
| DigitalOcean | Create Droplet → Advanced options → *Add initialization scripts* | Cloud Firewall |
| Hetzner Cloud | Create server → *Cloud config* | Firewall |
| A VM you run yourself | A cloud-init "NoCloud" seed, or follow step 4 by hand | Your network's firewall |

These menu names are a guide only: check your provider's documentation if they have moved.

## Step 5: Add it in CollHive

1. Open **Admin → System → Sandbox runners** and click **Add runner**.
2. Fill in:
   - **Display name**: how CollHive names it everywhere, such as "Render box".
   - **Address**: `https://<address>:8100`. CollHive accepts plain `http://` only for a runner on its own host.
   - **Access token**: the token from step 3. It is stored encrypted and never shown again.
   - **TLS certificate authority**: Option A, paste the whole of `ca.crt`, from `-----BEGIN CERTIFICATE-----` to `-----END CERTIFICATE-----`. Option B, leave it empty.
3. **Save.** CollHive checks the runner at once and shows the result. It saves even when the check fails, so you can fix the runner and use **Check now** from the row's actions.
4. The **Health** column should read "OK · checked …". CollHive checks every runner again every minute (the housekeeping loop; see [Scaling CollHive](scaling.md)).

If CollHive already has a runner (the one on its own host, for example), the new one is **not** the default, and nothing moves to it until you choose it (step 6) or use **Make default**, which moves every environment and service that follows the default. If it is CollHive's first runner, it becomes the default.

**With the Studio Assistant instead:** ask it, for example, "Add a sandbox runner called Render box at https://203.0.113.10:8100", and give it the token and the CA PEM when it asks. It shows a confirm card first; the token never appears in the card, the trace or the audit, and is removed from the conversation after the turn. It can also check a runner ("check the Render box runner") and move an environment or service. The model sees the token, so it reaches your LLM provider; use the page if your policy forbids that.

## Step 6: Move an environment or a service

1. Open the environment (**Admin → Tools → Environments**, then the environment) or the service (**Admin → Tools → Services**, then the service's **Settings** tab).
2. Under **Runs on**, choose the new runner. The choice "Default (…)" follows whatever the default runner is.
3. Confirm. CollHive tells you what happens:
   - its **running sessions end now** (and, for a service, its warm container and kept processes);
   - its **image is built again on the new runner** before the next call. Images live on each runner's own Docker daemon, so the first build on a new runner takes as long as a first build anywhere.
4. The environment's page shows the image build. When it is ready, new sessions start on the new runner.

Runs on accepts only enabled runners. A record whose runner is unreachable shows a "Runner unreachable" warning with the check's error.

## A GPU runner

An environment can ask for a **GPU** (for example to render Blender scenes with Cycles on the GPU). One sandbox gets one whole GPU for the length of its session. **This has not yet been tried on a real GPU host**: the steps follow the vendors' documented setup and CollHive's design, and are verified against fakes only.

**Keep the host for GPU sandboxes only.** A GPU gives code in the sandbox, often written by a model, a path into the GPU's kernel driver, a large piece of code running with full kernel rights. A sandbox escape through it lands on this host. Use a separate VM with nothing else on it, no cloud IAM role, and no other CollHive runner work you care about. CollHive enforces half of this: it gives GPU sandboxes only to a runner you mark **Dedicated to GPU sandboxes**.

### 1. Prepare the host

Start from the steps above (a runner host with Docker, TLS and a token), on a VM or machine with a GPU, then add the vendor's driver.

**NVIDIA:**
1. Install the NVIDIA driver for your GPU (most cloud GPU images ship it; check with `nvidia-smi` on the host).
2. Install the **NVIDIA Container Toolkit** and configure it for Docker, following NVIDIA's guide ("Installing the NVIDIA Container Toolkit"), which ends with:

   ```bash
   sudo nvidia-ctk runtime configure --runtime=docker
   sudo systemctl restart docker
   ```
3. Check that Docker can hand a GPU to a container:

   ```bash
   sudo docker run --rm --gpus all ubuntu nvidia-smi
   ```

   It prints the same table as `nvidia-smi` on the host. CollHive needs no CUDA on the host: the toolkit mounts the driver's libraries into each GPU sandbox, and CUDA or OptiX belongs in the environment's image.

**AMD:**
1. Install the `amdgpu` kernel driver (a recent distribution kernel has it; AMD's ROCm install guide covers `amdgpu-dkms`). There is no container toolkit for AMD: CollHive passes the device files itself.
2. Check the device files exist: `/dev/kfd` and one `/dev/dri/renderD<N>` per GPU.

   ```bash
   ls -l /dev/kfd /dev/dri/renderD*
   for n in /sys/class/drm/renderD*; do echo "$(basename $n) $(cat $n/device/vendor)"; done
   ```

   AMD GPUs show vendor `0x1002`. Note their `renderD<N>` names; an integrated GPU from another vendor has a render node too, and CollHive skips it.
3. ROCm or HIP belongs in the environment's image, not on the host.

**Intel:** (Arc, or a recent integrated GPU; Blender's oneAPI backend needs Arc or a newer integrated GPU, see the workspace's README.)
1. Use a Linux kernel with the `i915` driver or the newer `xe` driver bound to the GPU (`lspci -k` shows `Kernel driver in use: i915` or `xe`). There is no container toolkit for Intel: CollHive passes that card's render node itself, and no `/dev/kfd`. Intel's compute runtime and oneAPI belong in the environment's image, not on the host.
2. Find which `renderD<N>` is which card. A host often has an Intel integrated GPU next to an NVIDIA or AMD card, so do not guess:

   ```bash
   for n in /sys/class/drm/renderD*; do echo "$(basename $n) vendor=$(cat $n/device/vendor) device=$(cat $n/device/device) pci=$(basename "$(readlink -f $n/device)")"; done
   ls -l /dev/dri/by-path
   ```

   Intel GPUs show vendor `0x8086`. `/dev/dri/by-path` links each PCI address to its `card<N>` and `renderD<N>`, so the `pci=` above tells you which render node is the card you mean.
3. **Upgrade CollHive before adding an `intel:` entry to a runner.** An older CollHive cannot read a GPU report that lists Intel, so that runner would show failing checks until CollHive is upgraded (or the entry removed).
4. **Intel is listed, never discovered.** `SANDBOX_RUNNER_GPUS=all` does not include Intel GPUs (most NVIDIA and AMD hosts also have an Intel integrated GPU, often too old for Blender). To offer one, name its render node: `intel:renderD128`.
5. **WSL2 is not supported for AMD or Intel.** Under WSL2 those GPUs appear as the paravirtual `/dev/dxg`, not as a render node, so the runner refuses to start. (NVIDIA under WSL2 goes through the NVIDIA Container Toolkit, though a WSL2 machine is not a supported production runner host.)

### 2. Tell the runner which GPUs it may use

Add `SANDBOX_RUNNER_GPUS` to `/opt/collhive-runner/.env` (the compose file above already passes it to the runner):

```bash
echo "SANDBOX_RUNNER_GPUS=all" | sudo tee -a /opt/collhive-runner/.env > /dev/null
cd /opt/collhive-runner && sudo docker compose up -d
```

| Value | Means |
|---|---|
| `none` (or empty, the default) | No GPU sandboxes. |
| `all` | Every NVIDIA GPU the toolkit shows and every AMD render node. Never an Intel GPU. Refused if it finds none. |
| `nvidia:0,nvidia:1` | Those NVIDIA GPUs, by index (`nvidia-smi`'s first column) or UUID (`nvidia:GPU-…`, from `nvidia-smi -L`). |
| `amd:renderD128` | That AMD GPU, by its render node. Lists may mix vendors: `nvidia:0,amd:renderD129`. |
| `intel:renderD128` | That Intel GPU, by its render node. Only an explicit entry offers an Intel GPU: `nvidia:0,intel:renderD129`. |

At boot the runner checks each GPU with a short probe container, built from `debian:trixie-slim` (pulled the first time, so a host without internet access needs it loaded first). **If any check fails, the runner refuses to start**, and its log has one CRITICAL line saying why (see Troubleshooting below). It also refuses GPUs together with `ENVIRONMENT_RUNTIME=runsc`, and the same GPU listed twice (the same render node twice, or `nvidia:0` and that card's UUID).

Check it from the CollHive host with the `curl` from step 4: the answer now lists `"gpus"`, each with its id, vendor, model, memory and `held_by` (`null` when free).

### 3. Mark it dedicated, and give an environment a GPU

1. **Admin → System → Sandbox runners**, edit the runner (or add it, as in step 5), and check **Dedicated to GPU sandboxes**. Saving asks you to confirm the warning. After **Check now**, the panel lists its GPUs, and the list shows a "GPU" marker with how many are free.
2. Open the environment, choose this runner under **Runs on**, and on its **Size** card set **GPU** to **Any**, **NVIDIA**, **AMD** or **Intel** (choose a vendor when its software needs one: CUDA and OptiX need NVIDIA, HIP needs AMD, oneAPI needs Intel; **Any** also takes an Intel GPU the host listed). Options this runner can't serve are shown with the reason.

CollHive refuses anything that would leave a GPU environment on a runner that can't serve it: a save, a move, a new default runner (including the first runner added after the last one was deleted, when it isn't marked dedicated), clearing the flag while environments on it ask for a GPU (it lists them), and an import from a definition that asks for a GPU.

**One GPU per session, no queue.** When every GPU is in use, a new session is refused at once: "All 2 GPUs on «Render box» are in use; try again when a session ends." The GPU is free again when the session ends or expires. To serve more people at once, add GPUs or another GPU runner.

**On a cloud:** choose a GPU instance type (on AWS, for example, the G families with NVIDIA GPUs) and an image with the driver, or install it. Everything in [On AWS (EC2)](#on-aws-ec2) still applies, the security group and no IAM role in particular. GPU instances cost far more than the plain ones: stop the instance when nobody needs it; CollHive shows the runner as unreachable meanwhile.

## Checking it is used

- **Admin → System → Sandbox runners:** the **In use** column counts the environments and services on each runner, and links to them.
- **On the runner host:** `sudo docker ps --filter label=collhive.managed` lists the sandboxes running there; `sudo docker images 'collhive-env/*'` lists the images built there.
- **CollHive's health:** `curl -s https://<your CollHive domain>/api/health` includes `checks.sandbox_runners`: `"ok"`, or `"down"` when an enabled runner that something uses failed its last check. A `"down"` makes the top-level `status` `"degraded"`, but it does not make the CollHive container unhealthy.

## Upgrading

**The runner runs the same image and version as CollHive. Upgrade it in the same maintenance window.** `collhive.sh update` upgrades only the CollHive host; it never touches a remote runner.

1. Upgrade CollHive as usual (`./collhive.sh update`, after downloading `collhive.sh` from the release page and checking it against `SHA256SUMS` if this install predates it; see [DEPLOYMENT.md](../../DEPLOYMENT.md#upgrading-a-running-deployment)).
2. Read the new version from CollHive's `docker-compose.yml` (`grep -A1 '^  backend:' docker-compose.yml`) or Admin → Overview.
3. On the runner host, change **both** `image:` lines in `/opt/collhive-runner/docker-compose.yml` to that version, then:

   ```bash
   cd /opt/collhive-runner
   sudo docker compose pull
   sudo docker compose up -d
   ```

4. In CollHive, **Check now** on the runner.

Until both match, some calls can fail. A runner older than CollHive refuses settings it does not know, with a message such as "The sandbox runner «Render box» predates threads per call; update it …". Recreating the egress proxy cuts running sandboxes off the internet briefly; the runner reattaches it within a minute.

## Rotating the token

The runner accepts one token at a time, so calls fail between the two steps below. Do it in a quiet moment, and do the second step straight after the first.

1. Make a new token: `openssl rand -hex 32`.
2. On the runner host, replace `SANDBOX_RUNNER_TOKEN` in `/opt/collhive-runner/.env`, then `cd /opt/collhive-runner && sudo docker compose up -d` (it recreates the runner with the new token).
3. In CollHive, **Admin → System → Sandbox runners → Edit** the runner, put the new token in **Replace token**, **Save**. The check after the save should be OK.

Changing `SANDBOX_RUNNER_TOKEN` in CollHive's own `.env` does nothing for a runner added in the admin page: it only seeds the first runner of a new install.

## Removing a runner

**A runner that still works:**
1. Move every environment and service off it (step 6). The **In use** column shows what is left, with links.
2. Wait for sandboxes and builds still running on it to finish, or end them.
3. **Delete** it from its row. CollHive refuses while anything still uses it, and names what.
4. On the runner host, `cd /opt/collhive-runner && sudo docker compose down`, then delete the VM.

The default runner cannot be deleted while another runner exists: **Make default** on another one first.

**A runner that is gone for good** (the VM was deleted or will never come back): move the environments and services off it first, as above; CollHive cannot delete a runner that records still choose. If it still refuses because of sandboxes or builds recorded on that runner, it offers **Delete anyway**. That marks those sandboxes and builds as ended, asks the runner to remove them if it still answers, and deletes the runner. Use it only when the machine is really gone, or when you accept ending them.

## Troubleshooting

The **Health** column on the Sandbox runners page shows the last check's error. The runner's own log is `sudo docker compose logs sandbox-runner` in `/opt/collhive-runner`.

| What you see | What it means | What to do |
|---|---|---|
| "The *X* runner did not answer GET /healthz in time." | Nothing answered: a firewall drops the traffic, the address is wrong, or the VM is down. | Check the security group allows port 8100 from CollHive's IP (the IP may have changed). Run the `curl` from step 4 on the CollHive host. |
| "The *X* runner is not reachable (ConnectError)." | The host answered but nothing listens on the port. | `sudo docker compose ps` on the runner host. If the runner keeps restarting, read its log. |
| "The *X* runner's TLS certificate could not be verified (check the runner's certificate authority)." | CollHive does not trust the certificate. | Option A: paste `ca.crt` into the runner's **TLS certificate authority**. The certificate must name the exact host in the Address (`openssl x509 -in server.crt -noout -ext subjectAltName`). It may have expired (`-enddate`). Option B: `server.crt` must hold the full chain. |
| "The *X* runner refused this caller's credentials (the access token set for it differs from the runner's own)." | Wrong token. The runner's log says "refused a request without a valid bearer token". | Set the same token on both sides (see "Rotating the token"). |
| "The *X* runner is up but cannot reach Docker, so no sandbox can start." | The runner cannot use the Docker socket. | Check `DOCKER_GID` in `.env` matches `getent group docker \| cut -d: -f3`, then `sudo docker compose up -d`. Check Docker runs: `sudo systemctl status docker`. |
| `docker compose` refuses to start, saying "Set SANDBOX_RUNNER_TOKEN in .env" (or "Set DOCKER_GID in .env"). | The variable is missing from `/opt/collhive-runner/.env`. | Add it (step 4, item 4). |
| The runner container restarts in a loop; its log has a CRITICAL line. | A setting is wrong, and the line names it. | "SANDBOX_RUNNER_TLS_CERT=... is not a readable file": `sudo chown -R 10001:10001 /opt/collhive-runner/certs`. |
| "The sandbox runner «*X*» predates threads per call; update it …" | The runner is older than CollHive. | Upgrade it to CollHive's version (see "Upgrading"). |
| Every service call with a file fails with 413. | A reverse proxy or load balancer in front of the runner limits the body size. The setup in this guide has none. | If you add one, let it pass request bodies of **at least 27 MiB** and responses of **at least 24 MiB** ([DEPLOYMENT.md](../../DEPLOYMENT.md#execution-environments-the-sandbox-runner-optional)). |
| "Internet access needs the egress proxy: …" | A sandbox with internet access cannot start. The rest of the line says why. | "…its container 'collhive-egress-proxy' was not found" or "…is not running": `sudo docker compose up -d` and check `egress-proxy` is healthy. "Docker Engine 26.0 or newer is required…": upgrade Docker. "…its egress rule could not be written to the rules file…": the runner could not write to the `egress_rules` volume; check its permissions (the runner's log has the error). |
| A sandbox with internet access reaches nothing. | Only HTTP and HTTPS on ports 80 and 443 to public addresses work, by design. | Check the host's outbound traffic is allowed (security group outbound rules, a corporate firewall). |
| Image builds fail on the new runner. | Builds run on that runner's Docker daemon and pull the base image and packages from the internet. | Check the host's outbound internet access. A base image from a private registry has not been tested on a remote runner. |
| The runner refuses to start: "SANDBOX_RUNNER_GPUS: nvidia:0 failed its check: Docker refused the probe: could not select device driver "nvidia" …" | Docker can't hand out NVIDIA GPUs. | Install and configure the NVIDIA Container Toolkit ("A GPU runner", step 1), then `sudo docker run --rm --gpus all ubuntu nvidia-smi`. |
| The runner refuses to start: "… /dev/kfd …" or "… its device nodes could not be read …" | No AMD driver, or the render node named doesn't exist. | Install `amdgpu`; check `ls -l /dev/kfd /dev/dri/renderD*` and the name in `SANDBOX_RUNNER_GPUS`. |
| The runner refuses to start: "SANDBOX_RUNNER_GPUS: intel:renderD128 failed its check: … is not an Intel GPU" or "… could not be read" | The render node named is another vendor's card, or missing (or the host is WSL2, where Intel is `/dev/dxg`). | Match the name to the card with the `by-path` listing under Intel in "A GPU runner", step 1; load `i915` or `xe`. |
| The runner refuses to start: "SANDBOX_RUNNER_GPUS=all found no GPU: …" | Neither vendor's GPU was found. | Fix the driver, or set `SANDBOX_RUNNER_GPUS=none`. |
| "«*X*» is not dedicated to GPU sandboxes." | An environment asks for a GPU on a runner without the flag. | Check **Dedicated to GPU sandboxes** on the runner, or set the environment's GPU to None. |
| "«*X*» reports no NVIDIA GPU." (or "no GPU") | The runner's last check listed no matching GPU. | Set `SANDBOX_RUNNER_GPUS` on the runner host, restart it, and **Check now**. |
| "The sandbox runner «*X*» predates GPU sandboxes; update it." | The runner is older than CollHive. | Upgrade it (see "Upgrading"). |
| The cloud-init script did not finish. | One of its commands failed. | `sudo cat /var/log/cloud-init-output.log` on the VM; finish from step 4 by hand. |

## Not supported or not verified

- **GPUs on a real host.** GPU sandboxes are tested against fakes and Docker's request bodies only. No step of [A GPU runner](#a-gpu-runner) has been run on a real NVIDIA, AMD or Intel host yet. Intel GPUs report no memory (the `i915` and `xe` drivers expose none in sysfs), so the admin page shows "memory not reported".
- **GPUs for services.** Only environments get a GPU; a warm service container is shared between employees' calls.
- **gVisor** (`ENVIRONMENT_RUNTIME=runsc`) is not verified or supported. Leave it at `runc`.
- **Automatic failover.** None, by design: if a runner is down, its environments and services fail until it is back or you move them.
- **Not tested end to end on a real cloud yet:** the cloud-init script, the AWS and other cloud steps, and Let's Encrypt.
