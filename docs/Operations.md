# Operating a Seamless Migrate deployment: up, down, restart and scale

This guide shows how to bring a deployment up, take it down for a change, restart it, and scale it up or
down, on every platform Seamless Migrate runs on. One script does it all, the same way everywhere:

```bash
scripts/seamless-ctl.sh PLATFORM ACTION [ARGUMENTS] [OPTIONS]
```

| `PLATFORM` | What it drives | Through |
|---|---|---|
| `docker` | the single-host stack in `deploy/compose/` on Docker: a Linux machine's own Docker Engine, or on macOS the Colima profile `seamless` (SDD §17.1) | the Make targets (`make seamless-*`) |
| `podman` | the same stack on Podman 4.7+ | the Make targets with `SEAMLESS_ENGINE=podman` |
| `kubernetes` | the manifests in `deploy/kubernetes/` (Kubernetes 1.28+) | `kubectl` |
| `openshift` | the manifests in `deploy/openshift/` (OpenShift 4.16+) | `oc` |

The binding description is [SDD §17.2](SDD.md); `scripts/seamless-ctl.sh --help` prints the same options.
On a cluster, sections 4.7–4.13 run two replicas of the control plane: the HA control plane of 0.5.0, a Technology
Preview (SDD §25) - how to enable it, which replica leads, a failover, scraping each replica, and turning it off.
Section 7 also sets up what 0.5.0 adds: the conversion hosts' host keys (7.2), changed-extent tracking (7.3),
notifications (7.4) and project credentials, a Keystone user and an application credential per tenant project (7.5).
Section 8 holds the runbooks for what a migration leaves to the operator: Heat stacks, Octavia load balancers,
Designate zones and Manila shares (SDD §23.2).

---

## 1. What runs, and what "scale" means

A deployment has two parts:

* **The control plane** (`seamless`): the API, the dashboard and the **orchestrator** that drives every
  migration. One orchestrator runs against a database at a time: a lease in PostgreSQL elects the server that runs
  it, the *leader*, and the database checks the lease's epoch in every write a server makes, so a server that lost
  the lease writes nothing (SDD §8, §11, §25). The single host runs one control plane. On a cluster the Deployment
  runs one replica, or two on two nodes with the HA component (section 4.7): the leader runs the orchestrator, and
  the other replica relays the API and the event stream to it and takes over when it is lost.
  `strategy: Recreate` keeps one version running at a time.
* **PostgreSQL**, the system of record: plans, migrations, events, the dashboard users and the orchestrator's
  lease.

So **scaling** has two meanings here:

* **Scale between 0 and 1 - or 2 on a cluster.** `scale 0` stops the control plane (PostgreSQL keeps running),
  `scale 1` starts one replica, and on a cluster `scale 2` starts two, only with the HA component (section 4.7) and
  while `seamless-data` is ReadWriteMany (section 4.8). The script refuses any other count. A second replica adds
  availability, not capacity: the leader's orchestrator still drives every migration.
* **Capacity: scale the one control plane up or down.** `capacity` changes how much work it takes on at once -
  `SEAMLESS_MAX_CONCURRENT_MIGRATIONS` (default 10) and `SEAMLESS_MAX_CONCURRENT_CUTOVERS` (default 3) - and, on a
  cluster, its CPU and memory limits. Each concurrent migration needs about 250 MiB (an `ansible-playbook`
  process, [Performance.md](Performance.md) §8). The data itself is moved by the conversion hosts, so more
  throughput per migration comes from them (Performance.md), not from the control plane.

**Stopping is always safe.** When the control plane stops, its running steps end within the stop grace
(30 s on Compose, 60 s on Kubernetes and OpenShift), and every migration resumes from its last checkpoint when
it runs again (SDD §8). A planned stop can be made quieter with `--drain` (section 5). A stop releases the
orchestrator's lease, so the next start - or the other replica - takes it at once; a control plane that crashed
(killed, out of memory, its host or node lost) holds it until it lapses, at most 30 s after its last renewal, and
the API answers 503 `no_leader` meanwhile (section 4.10).

**Nothing deletes data.** `down` keeps the database and the data volumes (Compose) or the PVCs, Secrets and the
ConfigMap (clusters). Deleting them stays a deliberate, separate act: `make seamless-reset CONFIRM=yes` on
Compose, deleting the namespace or its PVCs on a cluster.

---

## 2. The actions at a glance

| Action | What it does | docker / podman | kubernetes / openshift |
|---|---|---|---|
| `up` | deploy or update everything, then wait until it runs | `make seamless-up` (`--demo`: `seamless-demo`) - builds, creates or recreates what changed | `apply -k` the overlay, then PostgreSQL at one replica and the control plane at the overlay's count - one, or two with the HA component (section 4.7) -, both rollouts awaited - PostgreSQL's extra pods, if it was scaled out, gone first; with the component, a `seamless-data` that is not ReadWriteMany refused before the apply |
| `down` | stop everything; the data stays | `make seamless-down` - containers removed, volumes kept | control plane to 0 (its running pod gone; an evicted pod is not waited for), then PostgreSQL to 0 |
| `stop` | stop the control plane alone | `make seamless-stop` | control plane to 0 replicas |
| `start` | start the control plane again | `make seamless-start` - the stopped container as it was, or a new one after `down` | PostgreSQL back to 1 first when it is not at 1 - each extra replica is a database of its own: named, awaited gone (by its pods, also when the count already reads 1), its PVC kept -, then the control plane at the overlay's count |
| `restart` | restart the control plane from its current configuration | `make seamless-restart` - recreated from `.env`, the compose files and the sources | `rollout restart` (the old pods end before the new ones start); a stopped control plane is started with one replica instead |
| `scale 0` / `scale 1` / `scale 2` | the control plane's replicas | `stop` / `start`; 2 is refused: one control plane per host | `stop` / `start` with one replica - with the HA component, HA turned off (section 4.13) / with two, only with the HA component and while `seamless-data` is ReadWriteMany (sections 4.7, 4.8) |
| `capacity` | scale the one control plane up or down | `--max-migrations`, `--max-cutovers` into `deploy/compose/.env`, then `restart` | `--cpu`/`--memory` checked by a server-side dry run (a limit the API server refuses changes nothing), the same settings into the ConfigMap, then one patch of the pod template - its limits and a restart -, one rollout; a failed patch or rollout - a LimitRange or quota refusing the new pod - is rolled back, the settings put back |
| `status` | what runs, and the API's health | `make seamless-ps` + `GET /api/v1/health` | the Deployment, the StatefulSet, the pods (+ with `--url` the health and the leading pod) |
| `logs` | follow the control plane's log | `make seamless-logs` | `logs deployment/seamless -f`: one pod's, not necessarily the leader's (section 4.9) |
| `resume` | start again the plans a `--drain` paused | `POST /plans/{id}/start` | the same, through `--url` |

Options: `--namespace NS` (clusters; default `seamless-migrate`), `--demo` (docker/podman `up`, `start`,
`restart`), `--drain FILE` and `--token-file FILE` (section 5), `--url URL`, `--wait-timeout S`, `--timeout S`
(how long a cluster rollout or wait may take; default 600, at least 1), and `--dry-run`, which prints every command
without running any. The exit status is 0 when done, 1 when a step failed, and 2 for a usage error or a refusal,
before anything changed:

```bash
scripts/seamless-ctl.sh kubernetes down --dry-run
+ kubectl -n seamless-migrate scale deployment/seamless --replicas=0
+ kubectl -n seamless-migrate wait --for=delete pod -l app.kubernetes.io/name=seamless '--field-selector=status.phase!=Failed,status.phase!=Succeeded' --timeout=600s
+ kubectl -n seamless-migrate scale statefulset/seamless-postgres --replicas=0
+ kubectl -n seamless-migrate wait --for=delete pod -l app.kubernetes.io/name=seamless-postgres '--field-selector=status.phase!=Failed,status.phase!=Succeeded' --timeout=600s
```

Exit status: `0` done, `1` a step failed, `2` a usage error or a refusal (nothing was run).

---

## 3. Tutorial: the single-host stack (Docker or Podman)

### 3.1 First start

On a **Linux server** with Docker Engine (Ubuntu, Debian, RHEL, Rocky Linux, AlmaLinux, Fedora), from the
repository root:

```bash
scripts/compose-init.sh                     # once: writes deploy/compose/.env and tokens.yaml, prints the admin token once
scripts/seamless-ctl.sh docker up           # or: docker up --demo (simulated clouds)
scripts/seamless-ctl.sh docker status
```

On **macOS**, start the dedicated Colima profile first (your other Docker contexts stay untouched):

```bash
make seamless-colima-up
scripts/compose-init.sh
scripts/seamless-ctl.sh docker up
```

With **Podman**, use the platform `podman` everywhere instead of `docker`:

```bash
scripts/compose-init.sh
scripts/seamless-ctl.sh podman up
```

The dashboard is at <http://127.0.0.1:8080/> (only loopback is published; from another machine use an SSH
tunnel: `ssh -L 8080:127.0.0.1:8080 you@server`). Save the admin token compose-init printed in your password
manager.

### 3.2 Day to day

```bash
scripts/seamless-ctl.sh docker status       # containers and GET /api/v1/health
scripts/seamless-ctl.sh docker logs         # follow the control plane's log (Ctrl-C to stop following)
```

### 3.3 Stop and start the control plane

```bash
scripts/seamless-ctl.sh docker stop         # or: docker scale 0 - PostgreSQL keeps running
scripts/seamless-ctl.sh docker start        # or: docker scale 1 - the same container, demo or not, as it was
```

### 3.4 After a change

| You changed | Run |
|---|---|
| a setting in `deploy/compose/.env` for the control plane (ports, concurrency, log level, memory) | `restart` |
| a Jev setting in `deploy/compose/.env` (`TYPESAFE_API_KEY`, `JEV_MCP_AUTH_TOKEN`, `COMPOSE_PROFILES=ai`) | `up` - they are the `jev` sidecar's, which `restart` (the control plane alone) leaves as it was |
| the sources (`git pull` of a new version) or `deploy/compose/compose.yaml` | `up` (rebuilds the image, recreates what changed) |
| `deploy/compose/tokens.yaml` (an entry added or removed by hand; `seamless token create` prints a new one) | `restart` |
| only want the control plane to start afresh | `restart` |

```bash
git pull --ff-only
scripts/seamless-ctl.sh docker up           # new version: the image is rebuilt, the control plane recreated
scripts/seamless-ctl.sh docker up --demo    # ... the same for a demo stack
```

`restart` keeps the mode the control plane ran in: a stack started with `up --demo` comes back a demo, a real
one a real one (`SEAMLESS_DEMO` in your environment or in `.env` wins when you set it). `up` does not: without
`--demo` it recreates the control plane in real mode, over the demo's database - give a demo stack `up --demo`.

### 3.5 Down for maintenance, and back

```bash
scripts/seamless-ctl.sh docker down         # every container removed; the pgdata and data volumes stay
# ... maintain the host: OS updates, a reboot, Docker updates ...
scripts/seamless-ctl.sh docker up           # a demo stack: up --demo
```

Take a backup before a change you cannot undo: the `pg_dump` recipe of
[deploy/compose/README.md](../deploy/compose/README.md#data-backup-reset).

### 3.6 Scale: capacity of the one control plane

```bash
scripts/seamless-ctl.sh docker capacity --max-migrations 16 --max-cutovers 4    # scale up
scripts/seamless-ctl.sh docker capacity --max-migrations 5 --max-cutovers 1     # scale down
```

The settings are written to `deploy/compose/.env` (the file keeps its other lines and its 0600 mode) and the
control plane restarts with them. The control plane's memory limit in `deploy/compose/compose.yaml` is `3g`,
sized for 10 concurrent migrations at about 250 MiB each: above 10, raise `deploy.resources.limits.memory` of the
`seamless` service there first - the script warns. On macOS the Colima profile itself has 6 GiB by default
(`SEAMLESS_COLIMA_MEMORY`): to give the VM more, stop the profile (`colima stop seamless`) and start it again with
the new size (`make seamless-colima-up SEAMLESS_COLIMA_MEMORY=10`); Colima takes a new CPU or memory count when it
starts a stopped profile, never a smaller disk.

The restart cuts off a cutover in flight like any stop. To let it end first, add `--drain` (section 5):
`scripts/seamless-ctl.sh docker capacity --max-migrations 16 --drain ~/.seamless/operator.token`.

---

## 4. Tutorial: Kubernetes and OpenShift

### 4.1 First deployment

Create the Secrets first (`deploy/openshift/secret-example.yaml` lists them; on Kubernetes also the TLS
secret `seamless-tls`), set your image in the kustomization (`newName`/`newTag`, or a digest), then:

```bash
scripts/seamless-ctl.sh kubernetes up       # apply -k deploy/kubernetes, the overlay's replicas, rollouts awaited
scripts/seamless-ctl.sh openshift up        # oc apply -k deploy/openshift
```

Both use the namespace `seamless-migrate`, which the kustomizations set. To deploy into another one, change
`namespace:` in the kustomization first and pass the same name with `--namespace` - `apply` refuses objects whose
namespace differs from the one given.

### 4.2 Day to day

```bash
scripts/seamless-ctl.sh openshift status --url https://seamless.apps.example.com    # pods, health, the leading pod
scripts/seamless-ctl.sh openshift logs      # one pod's log: with two replicas, see section 4.9 for the leader's
```

### 4.3 Stop, start and scale

```bash
scripts/seamless-ctl.sh kubernetes stop      # = scale 0: the control plane's pods end; PostgreSQL keeps running
scripts/seamless-ctl.sh kubernetes start     # the overlay's count, 1 or 2; PostgreSQL first when a down left it at 0
scripts/seamless-ctl.sh kubernetes scale 1   # one replica, until the next up or start restores the overlay's count
scripts/seamless-ctl.sh kubernetes scale 2   # two replicas on two nodes: the HA component and a ReadWriteMany claim
```

`scale 2` takes the HA component (section 4.7): without its NetworkPolicy the replicas cannot reach each other's API
port, so the relay is blocked and every request a follower relays gets 503 `no_leader`. Without it in the overlay,
`scale 2` is refused (exit 2) before anything changed - a `--dry-run` too, as the script reads the overlay's files -,
naming the overlay's two `components:` lines to uncomment. With the component, `scale 1` turns HA off and leaves the
component in place (section 4.13).

### 4.4 After a change

| You changed | Run |
|---|---|
| a manifest in the overlay (resources, NetworkPolicy, Route/Ingress, a new image tag) | `up` - the apply rolls the pod when its template changed |
| only the ConfigMap `seamless-config` (applied with `up`, or edited) | `restart` - settings are read when the pod starts |
| a Secret (clouds.yaml, tokens, the database URL, the AI keys) | `restart` |

### 4.5 Down for maintenance, and back

```bash
scripts/seamless-ctl.sh openshift down      # control plane to 0, then PostgreSQL to 0; PVCs, Secrets, ConfigMap stay
# ... cluster or storage maintenance ...
scripts/seamless-ctl.sh openshift up
```

With the backup overlay (`deploy/openshift/backup/`) installed, its nightly job fails while PostgreSQL is at 0
replicas. For a longer down, suspend it and resume it after `up`:

```bash
oc -n seamless-migrate patch cronjob/seamless-pg-backup -p '{"spec":{"suspend":true}}'
oc -n seamless-migrate patch cronjob/seamless-pg-backup -p '{"spec":{"suspend":false}}'
```

### 4.6 Scale: capacity of the one control plane

```bash
scripts/seamless-ctl.sh kubernetes capacity --max-migrations 20 --max-cutovers 4 --cpu 6 --memory 8Gi
```

The concurrency settings are patched into the ConfigMap and `--cpu`/`--memory` become the container's limits, in
one rollout. These are live changes: the next `up` (`apply -k`) brings the manifests' values back, so put a
lasting change into the overlay - `deploy/openshift/configmap.yaml` and the `resources:` of
`deploy/openshift/deployment.yaml` (or a kustomize patch of your own). The requests and limits there are sized for
10 concurrent migrations at about 250 MiB each: above 10 without `--memory`, the script warns, as on the single host.
With the HA component the limits are each replica's: either may lead.
The rollout restarts the control plane: add `--drain` and `--url` (section 5) to let the cutovers in flight end
first. A namespace's LimitRange or quota judges the new pod, not the Deployment the dry run checks: when the new pod
does not start within `--timeout`, the script puts the settings back and rolls the template back, so the control
plane runs again as it was, and exits 1 - check `kubectl describe replicaset` for the refusal. When the restored
pod is refused too - a LimitRange or a quota tightened since the last rollout -, the script says the template is
back but its pod is not available: roll back no further, and fix the limit or the quota. When the settings could not
be put back, it names them: set them in `seamless-config`, then `restart`, since the pod the rollback started read
the new ones.

### 4.7 Two replicas on two nodes: the HA component (0.5.0, a Technology Preview)

The HA component runs the control plane as two replicas on two nodes (SDD §17, §25.7). A lease in PostgreSQL makes one
of them the *leader*, which alone runs the orchestrator; the other, a *follower*, serves the dashboard, the API
documents, `/api/v1/health`, `/api/v1/ready` and `/api/v1/metrics` itself and relays every other API request, and the
event stream, to the leader (SDD §25.6). When the leader is lost the follower takes over and resumes the migrations
from their checkpoints, as a restart does, within about 35 s; one replica on a lost node takes about 12 minutes
(section 4.10). It is a Technology Preview until the lab's failover cases pass (QASuite LAB-HA01–LAB-HA05). The single
host keeps one control plane (section 1).

`deploy/openshift/ha/kustomization.yaml` sets:
* `replicas: 2`, with a required pod anti-affinity on the host name: the replicas run on two nodes;
* `strategy: Recreate`, kept: a rollout ends both old pods before it starts new ones, so one version runs at a time,
  and an upgrade stays an outage of the control plane, which `--drain` keeps cutovers out of (section 5);
* the PodDisruptionBudget `seamless`, `maxUnavailable: 1` with `unhealthyPodEvictionPolicy: AlwaysAllow`: a drain
  evicts one replica at a time, and a replica that is not ready never blocks it;
* `seamless-data` ReadWriteMany: the new leader reads the run directories the old one wrote;
* the NetworkPolicy `seamless-allow-relay`: the replicas reach each other's API port, TCP 8080, and nothing else;
* the NetworkPolicy `seamless-allow-ingress-from-monitoring`: the cluster's monitoring stack reaches each replica's
  API port, TCP 8080, alone, so that each replica is scraped on its own (section 4.12);
* `FORWARDED_ALLOW_IPS`, the cluster's pod network, so the leader's lockout and audit count the caller of a relayed
  request, never the follower.

**What it needs.**
* **Seamless Migrate 0.5.0 or later** on the control plane: an earlier version takes no lease, and two of its
  replicas would both drive the same migrations. Upgrade first (section 6), then enable the component.
* **Two nodes** the control plane may run on, each with room for the requests of `deploy/openshift/deployment.yaml`:
  either replica may lead. During a drain the evicted replica waits for a node without the other one, which leads
  meanwhile.
* **A ReadWriteMany storage class** for `seamless-data` that encrypts in transit: while a playbook runs, its run's
  secret files cross the storage network (Security.md C2-21). On OpenShift, a CephFS class of OpenShift Data
  Foundation (`ocs-storagecluster-cephfs`, commented in the component); the class and its encryption in transit are
  to be confirmed in the lab. Without a ReadWriteMany class the control plane stays one replica.
* **A database that outlives a node.** Two control plane nodes help only then: the bundled PostgreSQL is one pod, and
  while its node is down no replica leads (SDD §25.7). A database with high availability of its own - from an
  operator or a managed service - is the installation's to bring, with the settings of section 4.11.
* **The pod network in `FORWARDED_ALLOW_IPS`.** The component sets OpenShift's default, `10.128.0.0/14`, and
  `deploy/kubernetes/ha` the Kubernetes overlay's, `10.244.0.0/16` (k3s: `10.42.0.0/16`). A cluster with another pod
  network sets its own - the range the NetworkPolicies' `except` lists hold -, or the leader's lockout and audit count
  the follower instead of the caller. Never `*`.
* **`unhealthyPodEvictionPolicy`**, which the budget sets, is stable since Kubernetes 1.31 and beta, on by default,
  since 1.27; on NFR-10's 1.28 it is to be confirmed in the lab.
* **A database clock that slews**, never stepping forward by more than 10 s: the lease's times are the database's,
  and a larger step defeats the margin that keeps a deposed leader from acting beside the new one (SDD §25.4).
* **The monitoring stack's namespace** in `seamless-allow-ingress-from-monitoring`: OpenShift's
  `openshift-user-workload-monitoring`, which the component names, or on Kubernetes the namespace your Prometheus runs
  in, `monitoring` unless you set another in `deploy/kubernetes/ha` (section 4.12).

**Enabling it**, on a new installation or once `/data` moved (section 4.8):
1. Uncomment the two `components:` lines of the overlay you apply - `deploy/openshift/kustomization.yaml` on
   OpenShift; `deploy/kubernetes/kustomization.yaml` on Kubernetes, which includes the component through
   `deploy/kubernetes/ha` (there, never in `deploy/openshift` as well):

   ```yaml
   components:
     - ha
   ```

2. Unless the cluster's default class serves ReadWriteMany, uncomment the `storageClassName` patch of
   `deploy/openshift/ha/kustomization.yaml` and name the class.
3. Check `FORWARDED_ALLOW_IPS` against the pod network: in `deploy/openshift/ha/kustomization.yaml`, or in
   `deploy/kubernetes/ha/kustomization.yaml` on Kubernetes - there also the monitoring stack's namespace (section
   4.12).
4. Apply it, then see which pod leads:

   ```bash
   scripts/seamless-ctl.sh openshift up      # refused (exit 2) while seamless-data exists and is not ReadWriteMany
   scripts/seamless-ctl.sh openshift status --url https://seamless.apps.example.com    # ... leading pod: seamless-...
   ```

From then on `up` and `start` bring the control plane back to the component's two replicas, and `scale 1` runs one
until the next `up` or `start` - HA turned off, the component kept (section 4.13). Without the component in the
overlay, `scale 2` is refused (section 4.3).

### 4.8 Moving `/data` to a ReadWriteMany claim

An installation that ran one replica has `seamless-data` ReadWriteOnce, and a claim's access modes never change.
`up` with the component refuses it before it applies anything, and so do `start` and `scale 2`, with exit 2 and
`two replicas share seamless-data from two nodes ... move /data to a ReadWriteMany claim first`.
Make the claim again as ReadWriteMany and copy `/data` into it, once, with the control plane stopped: `/data` holds
the run directories with the warm state and the handover journals the migrations resume from, and the installation's
conversion key (SDD §7.2, §25.1), so a control plane started on an empty one would resume its migrations without
them. No lab has run this procedure yet - the ReadWriteMany class is one of the lab's open questions (SDD §25.10) -:
rehearse it in a namespace of its own first.

**First, drain and stop the control plane.** PostgreSQL keeps running, and no pod mounts `seamless-data` any more:

```bash
scripts/seamless-ctl.sh openshift stop --drain ~/.seamless/operator.token --url https://seamless.apps.example.com
```

**Then back up** the database (`deploy/openshift/backup/`) and snapshot `seamless-data` (volume snapshots, or
Velero/OADP; SDD §17).

**Then copy `/data` to a temporary claim, make `seamless-data` again as ReadWriteMany, and copy it back.** The copies
run `cp -a` in a pod of the control plane's own image, under its security context; the new claims ask for the size
the old one asked for, which the overlay's `pvc.yaml` must ask for too. Each step runs only when the one before it
succeeded, so a failed copy deletes nothing:

```bash
NS=seamless-migrate
IMAGE=$(kubectl -n "$NS" get deployment/seamless -o 'jsonpath={.spec.template.spec.containers[0].image}')
SIZE=$(kubectl -n "$NS" get pvc/seamless-data -o 'jsonpath={.spec.resources.requests.storage}')
CLASS=ocs-storagecluster-cephfs      # the class the component names - empty for the cluster's default
POD_SC='runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}'
# Kubernetes - the overlay's user and groups:  POD_SC="$POD_SC, runAsUser: 1001, runAsGroup: 0, fsGroup: 0"
claim() {  # NAME MODE [CLASS]: created, not applied, so the next apply -k takes it over as it is
  kubectl -n "$NS" create -f - <<EOF
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: $1}
spec: {accessModes: [$2], resources: {requests: {storage: $SIZE}}${3:+, storageClassName: $3}}
EOF
}
copy() {   # FROM TO: cp -a in a pod of the control plane's image and security context
  kubectl -n "$NS" create -f - <<EOF || return
apiVersion: v1
kind: Pod
metadata: {name: seamless-data-copy}
spec:
  restartPolicy: Never
  securityContext: {$POD_SC}
  containers:
    - name: copy
      image: $IMAGE
      command: [sh, -c, 'cp -a /from/. /to/']
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
      volumeMounts: [{name: from, mountPath: /from, readOnly: true}, {name: to, mountPath: /to}]
  volumes:
    - {name: from, persistentVolumeClaim: {claimName: $1, readOnly: true}}
    - {name: to, persistentVolumeClaim: {claimName: $2}}
EOF
  while phase=$(kubectl -n "$NS" get pod/seamless-data-copy -o 'jsonpath={.status.phase}'); do
    case $phase in
      Succeeded) kubectl -n "$NS" delete pod/seamless-data-copy; return ;;
      Failed) echo "the copy failed: kubectl -n $NS logs pod/seamless-data-copy" >&2; return 1 ;;
    esac
    sleep 5
  done
  return 1
}
claim seamless-data-move ReadWriteOnce && copy seamless-data seamless-data-move &&
  kubectl -n "$NS" delete pvc/seamless-data &&     # its data is in seamless-data-move, and in the snapshot
  claim seamless-data ReadWriteMany "$CLASS" && copy seamless-data-move seamless-data && echo "/data moved"
```

A copy that fails leaves its pod for `kubectl -n "$NS" logs pod/seamless-data-copy`: delete the pod before the next
try. `oc` takes the same commands.

**Last, enable the component and start it** (section 4.7): `up` finds `seamless-data` ReadWriteMany, applies the
overlay and starts two replicas. Check that `status` names a leading pod, resume the plans the drain paused (section
5), and once the migrations run, delete the temporary claim:
`kubectl -n seamless-migrate delete pvc/seamless-data-move`.

### 4.9 Which replica leads

Where to see which replica leads:
* **`status --url`** prints the health, then the leading pod - `leading pod: <pod>` - or
  `no replica leads: migrations wait until one takes over`:

  ```bash
  scripts/seamless-ctl.sh openshift status --url https://seamless.apps.example.com
  ```

* **The health:** `GET /api/v1/health` gives `leader`: `leading` - whether the replica that answered leads -, the
  lease's `holder` - the leading pod's name and 8 hex digits of its process -, its `epoch` and `since`, each null
  while no replica leads. Its `orchestrator` is the leader's, whichever replica answered, while its `status` field
  and `/api/v1/ready` judge the replica that answered: both replicas are ready while one leads (SDD §12, §25.6).
* **`seamless status`** in a pod prints the lease first, judged on the database's clock -
  `leader: <holder> (epoch <n>)`, `leader: none (the lease of <holder> at epoch <n> expired)` or
  `leader: none (no server took the lease)` -, then its table of the migrations:

  ```bash
  kubectl -n seamless-migrate exec deploy/seamless -- seamless status
  ```

* **The dashboard:** the session footer names the leading replica, or says "No replica leads", and while none leads
  the notice above every page says that migrations wait until one takes over.
* **The metrics:** `seamless_leader` is 1 on the replica that leads and 0 on a follower, and `seamless_leader_epoch`
  the lease's epoch as the replica read it, whose increases are the changes of leader (Performance.md §10.1). Each
  replica answers for itself, and a scrape through the Route reaches one of them at random: scrape each pod (section
  4.12).
* **The events:** `leader.acquired` - the new holder and epoch, the previous ones, its `cause` (`first`, `released`
  or `expired`) and how many migrations it `resumes` - and `leader.released`, on the Events page under Security.
* **The logs:** `scripts/seamless-ctl.sh openshift logs` follows one pod of the Deployment, not necessarily the
  leader; follow the leader by the name `status` gives: `kubectl -n seamless-migrate logs -f <leading pod>`. The
  leader logs `<holder> took the orchestrator lease with epoch <n> (<cause>)` and a follower
  `<holder> follows: <holder> holds the orchestrator lease at epoch <n>`; a deposed leader logs why, with the
  playbook process groups it killed, and each write the fence refused names both epochs:
  `the fence refused ...: this process's epoch is ..., the lease's is ...`.

### 4.10 A failover

* **A clean stop hands over at once.** A leader that stops - its pod evicted by a drain or deleted, a rollout,
  `stop` - stops its orchestrator, then releases the lease (`leader.released`): a follower takes it at its next try,
  within 2 s, and resumes the migrations from their checkpoints (`leader.acquired`, cause `released`); after a
  rollout or a `start`, the first replica that tries takes it.
* **A lost leader holds its lease until it lapses** - its pod killed, its node down, its network cut -, at most 30 s
  after its last renewal (`SEAMLESS_LEADER_LEASE_S`); the follower, which tries every 2 s, takes it then
  (`leader.acquired`, cause `expired`) and resumes every migration in `precopy`, `syncing`, `cutover`, `verifying`
  and `rolling_back` from its checkpoint, as a restart does. A leader drives the migrations again about 35 s after
  the loss (lease 30 s, retry 2 s, about 3 s to start), against about 12 minutes for one replica on a lost node (SDD
  §25.1, §25.5).
* **The old leader acts no more.** A leader that cannot renew its lease for 20 s - its renew deadline, two thirds of
  the lease - is deposed before the lease can lapse: it kills its playbooks, cancels its steps and starts nothing on
  a cloud, and the database refuses every write it still tries (SDD §25.4). It serves on as a follower and campaigns
  again, but takes its own lapsed lease only once the lease has been expired for 6 s - three retry periods -, so a
  healthy follower takes over first.
* **A lone replica** - one replica on a cluster, Compose, Podman, a server on SQLite - deposed by a stalled tick loop
  or a failed start waits that pause and takes its lease again within the lease, the pause and one retry period of
  its last renewal, about 38 s, and drives its migrations again after about 41 s (lease 30 s, pause 6 s, retry 2 s,
  about 3 s to start).
* **The downtime it adds.** A VM whose source is stopped stays down for the recovery time plus the work its step does
  again: a final delta pass starts over, and a destination server already created is found by its record or its name
  (SDD §7.2, §25.5). A migration before its stop loses time only. How long a playbook takes to reach its first task
  again is to be measured in the lab (QASuite LAB-HA01).
* **The API meanwhile.** A follower answers 503 `no_leader` with `Retry-After: 2` while no replica leads or the
  leader does not answer, and the dashboard says that migrations wait until a replica takes over. A relayed event
  stream ends when the leader goes; the dashboard reconnects with `?since=` and gets what it missed from the new
  leader, but the progress and log lines of the gap are lost, as across a restart.
* **A database outage** longer than the renew deadline (20 s) deposes the leader, a single replica's too: its steps
  are cancelled, and they resume once the database is back and a replica leads. A database restart or failover
  shorter than 20 s deposes nobody; the database's own times are to be measured in the lab (QASuite LAB-HA03).
* **After a failover**, the Events page shows `leader.acquired` with the new holder, its cause and the migrations it
  resumed; check that a VM whose cutover was cut off stopped once at the source and has one destination server.
* **To drill a failover** on a lab (QASuite LAB-HA01, LAB-HA02), `tests/e2e/ha-failover.sh openshift node` - or
  `kubernetes`, and `db` or `delete`: the mode is always given - takes the leading pod away during a cutover whose
  source is stopped, waits for another replica to lead and drive, and prints the seconds that took and, for each VM,
  the source stops, destination servers and phase changes the control plane recorded. Its header says what it needs:
  a viewer's token in `TOKEN`, the Route's URL, the plan, and for `node` and `db` your own command that powers the
  node off or cuts the pod off from PostgreSQL.

### 4.11 The database's settings for the lease

The lease runs on every PostgreSQL installation, one replica or two (SDD §25.11, decision 9), and a leader cut off
from the database must not hold its locks for long:
* **The server's keepalives:** `tcp_keepalives_idle` 10, `tcp_keepalives_interval` 5 and `tcp_keepalives_count` 6.
  A client that vanished is dropped within 40 s, and with it its session locks - a cut-off leader's VM-claim lock
  among them -, instead of after Linux's default of two hours idle and nine probes 75 s apart (SDD §17, §25.3).
* **`idle_in_transaction_session_timeout` 10 s for the application role:** a leader cut off inside a write holds its
  key-share lock on the lease's row no longer, so the next leader's takeover waits no longer for it (SDD §25.4).

The bundled PostgreSQL (`deploy/openshift/postgres-statefulset.yaml`) starts its server with all four - the image's
`run-postgresql` arguments, which it hands to `postgres` as `-c` options -, so they hold for whichever role the
control plane connects as; `pg_dump` and `pg_restore` lift the timeout for their own sessions. A database of your own
needs them set: the keepalives on its server - which of them a managed service lets you change is to be confirmed per
service -, and the timeout for the application role, the one in `SEAMLESS_DB_URL`:

```sql
ALTER ROLE seamless_app SET idle_in_transaction_session_timeout = '10s';
```

Check them as that role, over TCP: `SHOW tcp_keepalives_idle;` and `SHOW idle_in_transaction_session_timeout;`. With
the two-role model of Security.md §9.4, the application role also needs `SELECT`, `INSERT` and `UPDATE` on `leases`
once the owner role created the table - the owner's first start of 0.5.0 does -: without them no replica takes the
lease, and no migration advances.

### 4.12 Scraping each replica's metrics

Each replica answers `/api/v1/metrics` for itself: the same store figures, and its own `seamless_leader` - 1 on the
leader, 0 on a follower (SDD §18). A scrape through the Route reaches one replica at random, so `seamless_leader`
would alternate between 1 and 0 from one scrape to the next: scrape each pod instead. With the HA component the
NetworkPolicy `seamless-allow-ingress-from-monitoring` lets the cluster's monitoring stack do so - ingress from one
namespace to each replica's API port, TCP 8080, alone (SDD §17):
* **OpenShift:** `openshift-user-workload-monitoring`, where the Prometheus that monitors user-defined projects runs.
  A cluster admin enables that monitoring once (`enableUserWorkload: true` in the ConfigMap `cluster-monitoring-config`
  of `openshift-monitoring`), and creating the PodMonitor below takes the `monitoring-edit` role in
  `seamless-migrate`. The platform's own Prometheus in `openshift-monitoring` monitors OpenShift's namespaces
  and is not admitted. That the user-workload Prometheus reaches the pods from its namespace is to be confirmed in
  the lab (QASuite §7.2).
* **Kubernetes:** `monitoring` (kube-prometheus's) by default. Set the namespace your Prometheus runs in - a Helm
  release of kube-prometheus-stack runs in the one it was installed into - in `deploy/kubernetes/ha/kustomization.yaml`,
  the patch of `seamless-allow-ingress-from-monitoring`, before you apply the overlay.

The endpoint asks for a viewer's token unless `SEAMLESS_METRICS_PUBLIC=true` (Performance.md §10.1): give the scrape
one of its own - `seamless token create --name prometheus --role viewer` prints it with its entry for the
`seamless-tokens` Secret, or add a dashboard user with the viewer role -, kept in a Secret beside the control plane,
never on a command line, then point a PodMonitor at the pods' `http` port, one target per pod:

```bash
read -rs TOKEN && printf '%s' "$TOKEN" |
  kubectl -n seamless-migrate create secret generic seamless-metrics-token --from-file=token=/dev/stdin; unset TOKEN
kubectl -n seamless-migrate apply -f - <<'YAML'
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata:
  name: seamless
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: seamless
  podMetricsEndpoints:
    - port: http
      path: /api/v1/metrics
      authorization:
        credentials:
          name: seamless-metrics-token
          key: token
YAML
```

On Kubernetes your Prometheus must select PodMonitors of `seamless-migrate` (its `podMonitorSelector` and
`podMonitorNamespaceSelector`) and may read that namespace's pods. Then, with both replicas scraped:

```text
# replicas that lead: 1, and 0 during a failover (section 4.10)
sum(seamless_leader)

# the replicas scraped: 2 while both run
count(seamless_leader)

# the lease's epoch, the same on every replica: each increase is a change of leader
max(seamless_leader_epoch)
```

The policy opens the API port, not only `/api/v1/metrics` - a NetworkPolicy cannot tell paths apart -, to that one
namespace: every route asks there for the token it asks for through the Route. And that namespace's pods are in the
pod network `FORWARDED_ALLOW_IPS` trusts, so the address one of them writes in `X-Forwarded-For` is taken as its
caller's ([Security.md](Security.md) C1-13): name no namespace but your monitoring stack's. Without the component the
one replica is reached through the Route, which the base's policies admit alone.

### 4.13 Turning HA off, and removing the component

**Turning HA off** is `scale 1` - or the platform's own scale of the Deployment -, and the component stays (SDD §17.2):

```bash
scripts/seamless-ctl.sh openshift scale 1     # or: oc -n seamless-migrate scale deployment/seamless --replicas=1
```

One replica runs on the ReadWriteMany `seamless-data` as it runs on any claim, with the disruption budget and both
NetworkPolicies in place: nothing moves. It leads alone, with no follower to take over, so a lost node waits until
Kubernetes replaces the pod again (section 4.7). `up` and `start` restore the component's two replicas; to keep one
through them, set the `count` under the component's `replicas:` to 1 in `deploy/openshift/ha/kustomization.yaml`,
which the script reads. HA is on again with `scale 2`, or with the count back at 2 and `up`.

**Removing the component** moves `/data` back to a ReadWriteOnce claim first. A claim's access modes never change:
with the component's `components:` lines commented again, the overlay asks for a ReadWriteOnce `seamless-data`, and
`scripts/seamless-ctl.sh ... up` refuses it on the ReadWriteMany one before its apply (exit 2, nothing changed),
naming `scale 1` and this procedure: the apply would fail on the claim - `The PersistentVolumeClaim "seamless-data"
is invalid: spec: Forbidden: spec is immutable after creation ...` - after applying the rest (SDD §17.2; the owner's
decision of 2026-11-01). `up` refuses the component on a ReadWriteOnce claim the same way, at either count. Move it as
section 4.8 moved it, the other way round, with the control plane stopped. No lab has run this procedure yet: rehearse it in a namespace of its own first.

1. **Drain and stop the control plane** (section 5):
   `scripts/seamless-ctl.sh openshift stop --drain ~/.seamless/operator.token --url https://seamless.apps.example.com`.
2. **Back up** the database and snapshot `seamless-data` (section 4.8).
3. **Copy `/data` to a temporary claim, make `seamless-data` again as ReadWriteOnce, and copy it back**, with section
   4.8's `NS`, `IMAGE`, `SIZE`, `POD_SC`, `claim` and `copy`, and `CLASS` the class of the base's `pvc.yaml` - empty
   for the cluster's default:

   ```bash
   CLASS=
   claim seamless-data-move ReadWriteOnce && copy seamless-data seamless-data-move &&
     kubectl -n "$NS" delete pvc/seamless-data &&     # its data is in seamless-data-move, and in the snapshot
     claim seamless-data ReadWriteOnce "$CLASS" && copy seamless-data-move seamless-data && echo "/data moved back"
   ```

4. **Comment the two `components:` lines of the overlay again**, and delete what only the component made - an apply
   deletes nothing:

   ```bash
   kubectl -n seamless-migrate delete pdb/seamless networkpolicy/seamless-allow-relay \
     networkpolicy/seamless-allow-ingress-from-monitoring
   ```

5. **Start it:** `scripts/seamless-ctl.sh openshift up` applies the overlay - the Deployment loses the anti-affinity
   and `FORWARDED_ALLOW_IPS`, which the base leaves you to set to the router's addresses (Security.md §12) - and
   starts one replica. Check that `status` names the leading pod, resume the plans the drain paused (section 5),
   and once the migrations run, delete the temporary claim: `kubectl -n seamless-migrate delete pvc/seamless-data-move`.

A per-pod scrape (section 4.12) goes with the component: scrape the one replica through the Route, or keep a policy of
your own for it.

---

## 5. A planned stop: drain first, resume after

A stop is safe at any time, but a cutover cut off mid-way resumes after the restart with its source VM still
stopped, so its downtime grows by the length of the stop. Before planned maintenance, let the work in flight
end first:

1. **Store an operator token in a file only you can read.** The script reads the token from that file and
   hands it to curl through a header file in a private directory - never on a command line, where `ps` and
   the shell history would keep it ([Security.md](Security.md) §7.2):

   ```bash
   mkdir -p ~/.seamless && chmod 700 ~/.seamless
   read -rs TOKEN && (umask 077 && printf '%s\n' "$TOKEN" > ~/.seamless/operator.token) && unset TOKEN
   ```

   A file group or others may read is refused (`chmod 600` it). The token must be an operator's or higher:
   a drain pauses plans.

2. **Stop with `--drain`.** It pauses every running plan, so no new migration starts, and waits until no
   migration is in `cutover`, `verifying` or `rolling_back` (at most `--wait-timeout` seconds, default 1800);
   then it stops. Pre-copy and sync passes are not waited for: they resume after the restart.

   ```bash
   scripts/seamless-ctl.sh docker stop --drain ~/.seamless/operator.token
   scripts/seamless-ctl.sh openshift down --drain ~/.seamless/operator.token --url https://seamless.apps.example.com
   ```

   On a cluster with two replicas its calls reach the leader through the relay, whichever replica the Route sends
   them to (section 4.7).

   It prints the plans it paused. If a cutover is still in flight when the wait ends, it **stops nothing**,
   names the paused plans, and exits 1 - try again later, or stop without `--drain`. Any other end before the
   stop does the same: the API not answering during the wait, an interrupt (Ctrl-C). A plan whose pause got no
   answer, or an error from the server or a gateway (a 5xx), may be paused all the same: it is named too. One
   whose pause the API refused - any 4xx, answered before anything was applied - was not paused, and is not named.

   Every drain first checks what its action needs, so an action that would be refused pauses no plan: the
   token - one the API takes, an operator's or higher -; on the single host `make`, the Make targets' own checks
   (the Docker context or Podman, `deploy/compose/.env` and `tokens.yaml`) and a `SEAMLESS_HOST_PORT` that is a
   port from 1 to 65535, which Compose loads for every command; on a cluster `kubectl` or `oc`, a read of the
   Deployment - and of PostgreSQL's StatefulSet for `down` - and a server-side dry run of the action's first
   writes, so an expired login, a mistyped `--namespace` or a login that may read but not write shows before any
   plan is paused. `capacity` takes `--drain` too: it ends in a restart; on a cluster it also reads
   `seamless-config` and dry-runs its patches - and a timeout changes nothing.

3. **Start again, then resume the paused plans:**

   ```bash
   scripts/seamless-ctl.sh docker start
   scripts/seamless-ctl.sh docker resume --token-file ~/.seamless/operator.token plan-0001 plan-0002
   ```

   Or press **Resume** on each plan in the dashboard. On a cluster, `resume` needs `--url` too. A plan Start
   refuses - cancelled meanwhile, or one whose migration was blocked (409) - is named, the others start all the
   same, and the script exits 1: see that plan in the dashboard.

`--drain` and `resume` need `curl` and `python3` on the machine that runs the script. On a cluster whose Route
or Ingress uses a private CA, point curl at it: `export CURL_CA_BUNDLE=/path/to/ca.pem`.

---

## 6. Upgrading to a new version

Follow [RELEASING.md](../RELEASING.md) §9: back up, drain (section 5), roll the new image - `up` after `git pull`
on Compose, the new tag in the overlay and `up` on a cluster -, verify `GET /api/v1/health` names the new
version, then resume the plans.

The first pre-staging after an upgrade from a version before issue #112's fix adopts the conversion key: see
section 7.1.

**To 0.5.0**, which checks the conversion hosts' SSH host keys on every hop (`SEAMLESS_ANSIBLE_HOST_KEY_CHECKING`,
on by default; SDD §26.8): drain first (section 5). A cutover the upgrade cuts off resumes only once its hosts are
pinned - it checks them before the stop, and one whose source VM was already stopped is rolled back. After the
upgrade, run the check on each provider, or let the first pre-staging do it: a host 0.4.0 made is pinned once from
its console. A host whose console no longer prints the block blocks its plans until you declare its keys (section
7.2), or delete it and pre-stage again: a run to a host Seamless manages fails with "host key unknown", and a plan
whose host Seamless does not create gets `CONV_HOST_KEY_UNKNOWN`. 0.4.0's link keys go with the first 0.5.0 run on
each host pair; a link you made by hand stays yours to remove.

0.5.0 also brings the orchestrator's lease (SDD §25): every server takes it before it runs the orchestrator, and
`seamless status` and `GET /api/v1/health` name the leader (section 4.9). With the two-role database model, the
owner role's first start creates the table `leases`: grant the application role `SELECT`, `INSERT` and `UPDATE` on
it before the control plane runs as that role (Security.md §9.4); a database of your own needs the settings of
section 4.11. Enable the HA component only with a 0.5.0 image or later (section 4.7): `strategy: Recreate` ends
the old version's pod before the new one starts, so 0.4.0's unfenced orchestrator never runs beside a fenced one.

---

## 7. Troubleshooting

| Message | Meaning and fix |
|---|---|
| `scale takes 0 or 1 on docker ...` / `scale takes 0, 1 or 2 on kubernetes ...` | The single host runs one control plane, and a cluster one replica or two - one leads, the other relays to it (section 4.7): a further replica adds no capacity. To scale up, use `capacity`. |
| `scale 2 takes the HA component, which deploy/.../kustomization.yaml does not include ...` | `scale 2` on a cluster whose overlay does not include the HA component: without its NetworkPolicy the replicas cannot reach each other's API port, so the relay is blocked and every request a follower relays gets 503 `no_leader`. Enable the component - on a ReadWriteMany `seamless-data` (section 4.8) - by the two `components:` lines the message names, then `up` (section 4.7); one replica needs none: `scale 1`. Nothing was changed. |
| `two replicas share seamless-data from two nodes ... and it is ReadWriteOnce: move /data to a ReadWriteMany claim first ...` | `up` with the HA component, `start` restoring its two replicas, or `scale 2` found `seamless-data` ReadWriteOnce, which no apply can change: move `/data` (section 4.8). Nothing was changed. |
| `cannot read pvc/seamless-data in namespace ..., whose access modes two replicas need ...` | `kubectl` or `oc` cannot read the claim - an expired login, a mistyped `--namespace`, no access: nothing was changed. |
| `the HA component's replicas, the count up and start restore, must be 1 or 2 in deploy/openshift/ha/kustomization.yaml, not '...'` | The component's `replicas` count was edited: set it back to 2 - or to 1, which keeps HA off through `up` and `start` (section 4.13). Nothing was changed. |
| `The PersistentVolumeClaim "seamless-data" is invalid: spec: Forbidden: spec is immutable after creation ...` | `up` applied an overlay without the HA component over a ReadWriteMany `seamless-data`, whose access modes no apply can change: the apply refused the claim after it applied the rest of the overlay, and the script stopped (exit 1). Uncomment the component's two lines again and `up`, or remove the component as section 4.13 does, `/data` moved back to a ReadWriteOnce claim first. |
| `no replica leads: migrations wait until one takes over` | `status` found no replica holding the lease: a failover is under way (about 35 s, section 4.10), or no replica can take the lease - its log says why: the database out of reach, or the application role without its grants on `leases` (section 4.11). |
| `no_leader` (HTTP 503, `Retry-After: 2`) from the API | The replica that answered does not lead, and no replica leads or the leader does not answer: a failover is under way (section 4.10). Try again after two seconds. |
| `error: another server runs against this database` | A second `seamless serve` against one SQLite file: SQLite serves one server per database (SDD §25.3). Stop the other one, or use PostgreSQL. |
| `SRC_QUOTA_INSUFFICIENT`: `Project '...' of ... lacks the free quota for the copies of ...` / Cinder's `VolumeLimitExceeded` in a pass's log | A migration's copies are made in the source credential's project: each warm pass snapshots the VM's volumes and creates a temporary volume of each snapshot (and of the server image of an image-booted VM); a cold migration snapshots the boot volume and copies it. The snapshots' gigabytes count too. Naming one VM, its own copies do not fit: cold and warm are ineligible for it, and a plan without another strategy leaves it `blocked` with no eligible strategy; naming the plan's VMs, they do not fit together when their passes overlap. Raise the project's quotas - `openstack quota set --volumes <n> --snapshots <n> --gigabytes <n> <source project>` - and validate again; or let fewer passes overlap - a lower `max_parallel` on the plan's waves (lab finding #8, SDD §9.3). A storage handover makes no copies there, so the VM stays eligible for `storage_handover` (lab finding #34). |
| `the token file ... may be read by others` | `chmod 600` the file. |
| `xtrace (bash -x) is on ...` | Run without `bash -x`: it would print the token. |
| `a migration is still in cutover after 1800s: nothing was stopped` | A cutover outlasted `--wait-timeout`. Nothing was stopped and the plans stay paused: wait and retry, or raise `--wait-timeout`. |
| `on kubernetes the API is reached through the Route or Ingress: give its URL with --url` | `--drain`, `resume` and the health check need the external URL on a cluster. |
| `cannot tell the port the stack publishes: give SEAMLESS_HOST_PORT a plain value` | `deploy/compose/.env` sets `SEAMLESS_HOST_PORT` through a variable (a `$`), which only Compose can resolve: write the number itself. |
| `deploy/compose/.env gives KEY a quote it never closes, which Compose refuses with the whole file ...` | A line of `.env` - the named key's, whatever the shell sets and whatever a later line defines - opens a quote it never closes, and Compose refuses the whole file for every command, `make` included: close the quote. Nothing was paused or changed; only `resume`, which runs no Compose, can take `--url` past it. |
| `SEAMLESS_HOST_PORT is '...', no port ...` | The value is no port Compose can publish (an address in front, a stray character, a number outside 1-65535): write the number alone. |
| `the restart's Make target cannot read SEAMLESS_HOST_PORT ...` | The same, found before a `--drain`: nothing was paused or changed. |
| `deploy/compose/.env is missing` / `tokens.yaml is missing` | `make seamless-init` first; nothing was paused or changed. |
| `the token file '...' is empty` | The token file holds no token on its first line: write the operator's token into it (section 5); nothing was paused. |
| `... is needed for this action: ...` | A tool the action uses is not installed - `make`, `curl` and `python3` for a drain, `kubectl` or `oc` on a cluster: install it, and log in to the cluster; nothing was paused. |
| `cannot read the token file ...` | The path names no file this user can read: a typo, a broken link, a directory the user cannot enter. Fix the path or the permissions; nothing was paused. |
| `cannot tell who may read the token file ...` | `find` itself failed while judging the file's mode (not installed, an I/O error): fix that, then run again; nothing was paused. |
| `the token's role is 'viewer' ...` | A drain pauses plans: give an operator's token or higher. Nothing was listed or paused. |
| `the API at ... does not take this token (HTTP 401) ...` | The API refused the token itself (401: unknown or revoked; 403: it may not ask): give a current operator's token. Nothing was listed or paused. |
| `cannot ask the API at ... whose token this is (HTTP ...)` | The API did not answer `GET /api/v1/me` (HTTP 000: no answer; a 5xx: an error): is the control plane up, is `--url` right? Nothing was listed or paused. |
| `cannot read the API's answer to GET /api/v1/me` | The API answered something that is not its `/me` JSON - `--url` names another service. Nothing was listed or paused. |
| `cannot list the running plans at ...` | The API did not list the running plans: is the control plane up? Nothing was paused. |
| `cannot read the plans the API returned` | The listing answered something that is not the API's JSON - `--url` names another service, or a proxy answered with its own page. Nothing was paused. |
| `the API at ... locks this address out after failed attempts (HTTP 429)` | Too many failed sign-ins from this address (Security.md, the lockout): wait a minute, check the token, drain again. Nothing was listed or paused. |
| `make seamless-check-context ... refused ...` | The Make targets' own checks refused before the drain (`down` runs `seamless-check-context` alone, the others `seamless-check-env` too) - the line above says why (the Colima profile or Docker context, `.env` or `tokens.yaml`): nothing was paused or changed. |
| `cannot read deployment/seamless in namespace ...` | `kubectl` or `oc` cannot read the namespace - an expired login, a mistyped `--namespace`, no access: nothing was paused or changed. |
| `cannot read statefulset/seamless-postgres in namespace ...` | The same for PostgreSQL's StatefulSet, which `up`, `start` and a `down --drain` read first: nothing was paused or changed. |
| `kubectl may not ... (a server-side dry run refused it)` / `oc may not ...` | The login may read the namespace but not change it (the `view` role): the drain dry-runs the action's first writes before it pauses a plan. Log in with a role that may scale and patch the Deployment (and PostgreSQL's StatefulSet for `down`); nothing was paused or changed. |
| `a server-side dry run refused the pod template's patch ...` | `capacity`'s patch of the Deployment was refused before anything changed - a limit below the request, an admission rule (a LimitRange, a quota), or a login that may not patch the Deployment; the API server's line above says which. Nothing was paused or changed. |
| `cannot read seamless-config in namespace ...` | `capacity` cannot read the ConfigMap whose settings it changes - a mistyped `--namespace`, no access: nothing was paused or changed. |
| `no StatefulSet seamless-postgres in namespace ...: run up first` | `start` found no PostgreSQL there: run `up` first, or check `--namespace`. |
| `the API refused to pause plan ... (HTTP 4xx): it was not paused` | The API answered before it applied anything - the plan no longer running, a token it no longer takes, a plan another writer keeps changing: it was not paused and is not named for `resume`. Nothing was stopped; look at that plan, then drain again. |
| `the API answered HTTP 5xx to the pause of plan ... - it may be paused all the same` | The API or a gateway (a Route's 502 or 504) answered an error after the request reached it: the plan may be paused, so it is named for `resume`; nothing was stopped. |
| `Colima profile 'seamless' is not running. Run: make seamless-colima-up` | macOS: start the profile first. |
| `Docker Engine does not answer ...` | Linux: `sudo systemctl enable --now docker` and join the `docker` group. |
| `the namespace from the provided object ... does not match` | `--namespace` differs from the kustomization's `namespace:`; change both (section 4.1). |
| `the control plane did not become healthy in 300 s` | `scripts/seamless-ctl.sh docker logs` shows why (a database password that no longer matches the volume, a port in use). |

The tests that pin the script's behaviour are `seamless/tests/test_seamless_ctl.py` (stub tools record every
call; QASuite FR-25).

### 7.1 The conversion key: one per installation (issue #112)

Every OpenStack plan reaches the managed conversion hosts with one conversion key, `/data/conversion/ssh.key` and
`ssh.key.pub` (directory 0700, key 0600). The link key between the two hosts is one per run (section 7.2).

Before a pre-staging that deploys conversion hosts, the control plane reads the `os_migrate_conv` keypair on each side
whose host it manages (`conversion_host.manage: true`). It compares keys by type and base64, never by the comment.
Then:
- **No installation key yet** (the first pre-staging after the upgrade):
  - When every keypair that exists holds one plan's key, that plan's key pair is copied, never moved, to
    `/data/conversion/`.
  - When neither side holds the keypair, the deploy generates a new key there.
  - Plans in flight keep their own key for their runs until the installation key exists, so a warm migration waiting
    at its cutover gate keeps syncing across the upgrade.
- **A cloud whose keypair holds an earlier plan's key** (one that a plan on other credentials deployed before the
  upgrade) is re-keyed by the pre-staging first:
  1. It logs in to that side's conversion host with the earlier key.
  2. It adds the installation key to the SSH user's `~/.ssh/authorized_keys`.
  3. The deploy then replaces the keypair.

  No host is recreated, and a migration on the host goes on: the earlier key stays authorized.

In the cases below the pre-staging is refused before any playbook runs, and nothing changes on either side. The plan
fails; one with a migration in flight keeps running and pre-stages again every 60 s. The `plan.updated` "pre-staging
failed" event carries the message.

| Message | Meaning and fix |
|---|---|
| `the os_migrate_conv keypairs of <source> (SHA256:...) and <destination> (SHA256:...) hold different keys, and this installation has no conversion key yet to re-key them to` | Each cloud holds another plan's key. Make one of them the installation key (below) and start the plan again: the other side is then re-keyed. |
| `the os_migrate_conv keypair of <provider> (SHA256:...) holds a key that neither this installation's conversion key nor any plan's matches, so its conversion host can be neither reached nor re-keyed` | The keypair was made outside this installation, or its plan's directory is gone. Restore that directory from a backup. If no migration uses that cloud's conversion host, you can instead delete the host and the keypair with that provider's credentials (`openstack server delete <host>`, `openstack keypair delete os_migrate_conv`) and start the plan again. |
| `the installation's conversion key /data/conversion/ssh.key has no readable public key beside it (/data/conversion/ssh.key.pub)` | In the container, run `ssh-keygen -y -f /data/conversion/ssh.key > /data/conversion/ssh.key.pub`, then start the plan again. |

Run these in the control plane's container (Compose: `docker compose ... exec seamless sh`; a cluster: `oc rsh
deploy/seamless` or `kubectl exec -it deploy/seamless -- sh`):

```bash
# which key a fingerprint of the message is
for k in /data/conversion/ssh.key.pub /data/plans/*/osm/conversion/ssh.key.pub; do
  [ -f "$k" ] && echo "$(ssh-keygen -lf "$k" | cut -d' ' -f2) $k"
done
# make a plan's key the installation key: the .pub first (the private key's presence marks the key)
PLAN=<the plan id>
mkdir -p /data/conversion && chmod 700 /data/conversion
cp -p "/data/plans/$PLAN/osm/conversion/ssh.key.pub" /data/conversion/
cp -p "/data/plans/$PLAN/osm/conversion/ssh.key" /data/conversion/ && chmod 600 /data/conversion/ssh.key
```

Other cases:
- **Hosts you manage yourself** (`manage: false`) are never read or changed. Add `/data/conversion/ssh.key.pub` to
  their SSH user's `authorized_keys` once.
- **Plans in flight on another cloud pair after the upgrade:**
  1. If a run fails with `Permission denied (publickey)`, authorize the installation key on both of that plan's
     conversion hosts, logging in with the plan's earlier key:
     `ssh -i "/data/plans/$PLAN/osm/conversion/ssh.key" <ssh_user>@<host> 'cat >> ~/.ssh/authorized_keys' <
     /data/conversion/ssh.key.pub`.
  2. Then retry the migration.

  The next pre-staging on that pair also replaces its keypair.
- **Re-keyed hosts** keep the earlier key authorized. Once no plan of that key is in flight, remove its line by hand
  (Security.md §6.4).

### 7.2 The conversion hosts' SSH host keys (0.5.0)

Every hop of the data path checks a conversion host against a key known before the first connection (SDD §26): the
key Seamless injected when it created the host, the key its console printed at first boot, or the keys you declare.
The provider page shows each host's **Host keys** - the fingerprints, where they came from (`Declared`, the pin's
`injected` or `console`), the server and the time - and warns while `SEAMLESS_ANSIBLE_HOST_KEY_CHECKING` is `false`
(then no hop checks a key, and validation adds the warning `CONV_HOST_KEYS_UNCHECKED` to every plan).

**Declaring a host's keys.** For a host you bring (`conversion_host.manage: false`, a VMware destination's
conversion host), or one whose console does not print the `SSH HOST KEY KEYS` block, read the keys on the host
itself - on its console, or over a connection you trust for another reason:

```bash
cat /etc/ssh/ssh_host_ed25519_key.pub   # and ecdsa or rsa, if sshd offers those
```

Paste them, one per line, into **Host keys** of the provider form (`PATCH /api/v1/providers/{id}` →
`conversion_host.ssh_host_keys`). A line that is no public key is refused by name, never quoted back. Declared keys
win over the pin; clear them to go back to it. They are the keys of the provider's own host - the one its own
credential reaches, which every plan without a project on that side uses - and of no project's host (SDD §26.10
decision 12).

**A project's conversion host** (SDD §26.4, §26.10 decisions 11 to 14). A plan with a project on a side deploys its
own conversion host in that project, with the project's credential, under the provider's `conversion_host.name`
(else `os_migrate_conv_src` or `os_migrate_conv_dst`). Its pin is the project credential's, set from the key its
pre-staging injects, or from its console by the plan's first run when the host exists without a pin; deleting the
credential deletes the pin with it. The provider's declared keys do not reach the host, and it is looked up by its
name in its project alone, never at the provider's address. It takes a new floating IP of its own project on the
host's external network - never one the project holds detached, such as a tenant's own or an address a keep-address
plan reserved - and counts against that project's quotas, the floating IP's included. The provider's
`conversion_host.address` stays its own host's; deployed without it, that host still takes a floating IP its
credential's project holds detached when there is one, else a new one, as upstream's role does.

**A plan blocked by `CONV_HOST_KEY_UNKNOWN`.** The plan needs a host that has neither declared keys nor a pin and
that Seamless will not create, or whose pin belongs to another server than the one the host resolves to. The message
names the host by its side, provider and name - "in project ..." for a project's host:

- **The provider's own host:** declare its keys as above; or, while it has no pin, let the provider check pin it
  from its console (its image's cloud-init prints the `SSH HOST KEY KEYS` block); or, for a host Seamless manages,
  delete it and start the plan again: the pre-staging creates it with an injected key and pins it.
- **A project's host** (above), which declared keys do not reach: delete it in that project and start the plan
  again - the plan's pre-staging creates it there with an injected key and pins it as the project credential's pin.
  One without a pin needs nothing: the plan's first run pins it from its console with that project's credential.

**A refused key.** A run that meets another key fails at once and for good: the migration's reason starts with
`host key refused:` and names the side, the server, the address, the pinned and the offered fingerprints, and the
event `conversion_host.key_refused` (Events, under Providers and Security) carries the same - alert on it, since a
refused key may be an attack. A cutover checks both hosts and its link before the source VM stops, so the source keeps
running; one whose source was already stopped rolls back. Find out why the key changed before anything else:

- **The host was rebuilt or replaced** (the reason `conversion host replaced:`, or the provider's check reporting
  it - in its status for the provider's own host, in the project's entry for a project's): a conversion host deleted
  and created again under its name is a new server, and the old pin does not apply. For the provider's own host,
  declare the new host's keys, or delete it and let a pre-staging create and pin it again; for a project's host,
  delete it and let the plan's pre-staging create and pin it again - declared keys do not reach it.
- **The image regenerated its keys** (a host Seamless created that "does not present" its injected key): check the
  image's cloud-init (`ssh_deletekeys`, `ssh_keys` honoured; SDD §26.3), then delete the host and pre-stage again.
- **Neither**: treat the host's network as compromised (Security.md §13), and do not declare the offered key.

Seamless never accepts a refused key on its own: no prompt, no `accept-new`, no new pin for the same server. The way
out is always a declared key - the provider's own host's alone - or a host pre-staged again.

**The link between the hosts.** Each run makes its own link key on the destination host and writes one restricted
line into the source host's `~/.ssh/authorized_keys` (comment `seamless-link workload=<server id> run=<run>`); the run
removes both when it ends. A run also removes its migration's earlier lines and every expired one, and the first
0.5.0 run on a host pair removes 0.4.0's `CONVERSION LINK KEY` block and the destination's `~/.ssh/id_rsa` when it
holds the plan's old link key. A link you made by hand - another comment, another key - is yours to remove.
### 7.3 Changed-extent tracking: the Ceph user, its key and the route (0.5.0)

Changed-extent tracking (SDD §28, FR-26) lets a warm migration's final pass read only the chunks Ceph's `rbd diff`
lists between Cinder's pass snapshots, instead of scanning every disk on both sides: the downtime loses its scan term
(Performance.md §4.6). It is **generally available in 0.5.0**: LAB-CE01–CE07 and PERF-E2E-SM1b passed on 2026-12-15
on RHOSP 17.1 with RHCS 6.1, with the release's waivers (QASuite §13.1c). A disk that cannot use extents scans in
full, as before, with its reason recorded; tracking never fails a pass.

**On by default where the source has Ceph access** (SDD §28.9, §28.11 decision 8). The source provider's Ceph access
stays the admin's to declare (items 1–3). Once the provider holds `ceph` and its key (`ceph.key_updated_at` set), a
plan created without `extent_tracking` tracks extents, and the plan form's switch starts on for that source; a plan
created before, or with an explicit value, keeps its own. Turn it off for a plan with that switch or
`extent_tracking: false` (item 5).

**What qualifies.** A Cinder volume, not encrypted, whose pool is of the `rbd` family on the provider's cluster: the
source check reports each `rbd` entry of `storage_backends` with its `ceph_fsid` and `ceph_pool`, read from Cinder's
`location_info`, and a disk qualifies when that fsid is the provider's. Image-booted disks, encrypted volumes, volumes
of another backend and volumes whose `host` or `name_id` the credential cannot read (admin reads under the default
policies) stay untracked: the validation says so (`EXTENT_TRACKING_PARTIAL`, each disk and why).

**1. The Ceph user** (owner decision 3, SDD §28.11). A metadata-only user: it computes fast diffs from the images'
object maps and cannot read a volume's data. Run it on a monitor with the address of the *source* conversion host
and every pool it reads: each tracked pool (`volumes` below) and each pool that holds a parent of a tracked volume.
A volume Cinder created from a Glance image on the same cluster is a copy-on-write clone of that image
(`rbd info volumes/volume-<id>` shows `parent: images/<image id>@snap`), and librbd opens the parent to open the
clone: without the parent's pool, the clone's query fails ("rbd exited with status 1", `query_failed`) and its disk
scans in full (SDD §28.4, lab finding #25).

```bash
POOLS="volumes images"   # the tracked pools, and the pools of their clones' parents
HOST=<the source conversion host's address on the Ceph public network>
OSD=""
for pool in $POOLS; do
  for obj in rbd_header. rbd_object_map. rbd_id. rbd_directory rbd_info; do
    OSD="${OSD:+$OSD, }allow r class-read pool=$pool object_prefix $obj network $HOST/32"
  done
done
ceph auth get-or-create client.seamless mon "profile rbd network $HOST/32" osd "$OSD"
```

For a user that exists, `ceph auth caps client.seamless mon "profile rbd network $HOST/32" osd "$OSD"` replaces its
caps with these. The lab confirmed that this object set diffs a clone of `images` (LAB-CE01 on RHOSP 17.1 and RHCS 6:
passes `checked`, then `read`), and LAB-CE04 confirmed that it refuses a volume's data (`rbd export` refused at the
first data object, 2026-12-15). If the metadata-only user cannot diff, the fallback is `osd "profile rbd-read-only pool=$POOL network $HOST/32"`, which
reads every tenant's volumes of the pool - keep the `network` limit. Nothing writes: Cinder makes and deletes every
snapshot. A `network` cap refuses the key from any other address (LAB-CE04: the client never completes its
authentication, a hang that the query's 300 s timeout ends as `query_failed`), so a re-created managed conversion host
with a new address needs `ceph auth caps` again. `client.seamless` is the default `client` of the provider's `ceph`;
another name goes into `ceph.client`.

**2. The route.** The source conversion host reaches the monitors (TCP 3300, and 6789 for messenger v1) and the OSDs
(TCP 6800–7300) of the Ceph public network; open them to that host's address alone (Security.md §6.4, §8). A managed
conversion host sits on its own tenant network behind a router, and a director-deployed RHOSP 17.1 keeps Ceph on its
isolated Storage network: either route the conversion network there, or use an existing conversion host
(`conversion_host.manage: false`) that already reaches Ceph. The control plane never talks to Ceph. The pre-staging
of a plan that tracks extents installs `ceph-common` on the source host (`os_migrate_conversion_host_ceph_client`,
`conversion_host_content`); the image's repository must carry it.

**3. Ceph access on the provider, and the key.** An admin sets the source provider's `ceph` - the cluster's `fsid`
(`ceph fsid`), its monitors as the conversion host reaches them, the `client` - with `PATCH /api/v1/providers/{id}`
or the dashboard's provider page, then writes the key, write-only. The key never goes on a command line: pipe it from
`ceph auth get-key` into a request body, with the token in a header file as section 5 does.

```bash
PROVIDER=<the source provider id>
ceph auth get-key client.seamless \
  | python3 -c 'import json, sys; print(json.dumps({"key": sys.stdin.read().strip()}))' \
  | curl -sS -X PUT "$URL/api/v1/providers/$PROVIDER/ceph-key" -H @"$HEADER_FILE" \
         -H 'Content-Type: application/json' --data-binary @-
```

`GET /api/v1/providers/{id}` then shows `ceph.key_updated_at` and nothing of the key: it lives in the secret store
as `provider-{id}.ceph`, reaches each run as 0600 files beside `secrets.yml`, deleted with it, and the conversion host
as a 0700 directory for one query, removed after it (SDD §13.3, §28.8; Security.md C4-08). The event
`provider.credentials_updated` names the secret, never a value. Writing the key keeps the provider's status and check
report (the check reads no Ceph), so a key rotated while a tracked warm migration runs reaches its next pass, and a
key Ceph refuses shows there as `query_failed` (SDD §12, §28.5). `ceph: null` on the provider, and the provider's
deletion, delete the secret: delete the Ceph user at the cluster then.

**4. The snapshot quota.** A tracked volume keeps the Cinder snapshot of its last completed pass as the diff base
until the next pass completes: one more snapshot per volume than today, two during a pass. Raise the source project's
quota before the first tracked plan: `openstack quota set --snapshots <n> --project <source project>` (and
`--gigabytes` where snapshots count against it). The validation counts the bases: `SRC_QUOTA_INSUFFICIENT` names what
does not fit (section 7). The cutover deletes the bases with the final snapshot's cleanup; a
rollback, a cancel and a change of strategy delete them too.

**5. The plan.** `extent_tracking: true` on the plan (`PATCH /api/v1/plans/{id}`, `seamless plan apply`, or the plan's
page, whose settings switch it for an operator); refused with 422 on a VMware source. It may change at any time - a
running or paused plan keeps its status and nothing needs validating again (SDD §28.9): off, the next pass scans; on,
the next pass checks, and a disk turned on mid-way scans in full until a check of it passed (SDD §28.5). The validation warns with `CEPH_ACCESS_MISSING` when the source has no Ceph access, no key or no `rbd` pool of
its fsid: every pass scans in full then.

**6. Reading each pass's extent use.** `GET /api/v1/migrations/{id}` carries `sync_passes[].extents`, one entry per
device, and the migration page shows them; `migration.sync_pass` events carry the same (SDD §28.5):

| `mode` | Meaning | What to do |
|---|---|---|
| `checked` | a full scan that compared the extents with what changed; `missed: 0` proves the tracker on this disk for that interval; `query_s` is the query's time | nothing: the pre-copy and keep-warm passes check (owner decision 5) |
| `checked`, `missed > 0` | the extents missed a write: the disk scans in full from then on, and `EXTENT_TRACKING_MISSED` is raised | read the compute nodes' librbd and the cluster's release (item 7); the migration completes, with the scan in its downtime |
| `read` | the final pass read only the listed chunks: the downtime lost the scan | nothing |
| `scanned`, `first_pass` / `unchecked` / `no_base` | the first pass, or no check of the disk passed yet, or no base is recorded (the first pass after a rollback that created a server, LAB-CE06) | nothing: the next pass checks |
| `scanned`, `not_tracked` / `encrypted` | the disk does not qualify (item "What qualifies") | expected; `EXTENT_TRACKING_PARTIAL` named it at validation |
| `scanned`, `base_gone` / `resized` | Cinder no longer has the base snapshot `available`, or the volume's size or `name_id` changed (a retype, an extend) | expected after such an operation; the next pass checks again |
| `scanned`, `assumed_zero` | the base pass ran with `os_migrate_warm_assume_zero` and did not read the destination in full | the next `checked` pass proves the destination; keep `assume_zero` off for tracked plans |
| `scanned`, `query_failed` | `rbd diff` failed, took longer than its timeout (300 s) or listed an extent beyond the volume | the monitors unreachable, the key or the caps wrong, fast-diff off or the object map invalid (`rbd info` shows `object map invalid`/`fast diff invalid` flags; `rbd object-map rebuild <pool>/volume-<id>` as admin): fix, the next pass checks again |
| `{}` | the plan does not track extents | - |

A final pass that scanned keeps today's downtime for that disk; the estimate says so beforehand
(`Migration.tracked_disks`, Performance.md §4.6), and the calibration of the query time
(`observed_extent_query_s`) comes from the checked passes.

**7. The Ceph releases.** Ceph #61616 ("volume data corruption when using rbd-mirror w/failover"): an object map
forked for a snapshot taken under I/O could miss writes, so an `rbd diff` of those snapshots "may be incomplete". The
librbd fix is in Pacific 16.2.14, Quincy 17.2.7 and Reef 18.1.2 and every later release (Squid 19). The map is kept by
the image's writer - QEMU's librbd on the **source compute nodes** -, whose version no OpenStack API shows, and RHCS
6.1, which RHOSP 17.1 supports, is built from Quincy 17.2.6: RHCS carries the fix from **17.2.6-84** on (rhbz#2216186,
the backport of upstream PR #52109; the lab's RHOSP 17.1 runs 17.2.6-277, LAB-CE02). Read both before the first
tracked plan and record them:

```bash
ceph versions                                   # the cluster: mon, osd, mds by release
# each source compute node's librbd (RHOSP 17.1 runs the modular libvirt daemons in containers):
sudo podman exec nova_virtqemud rpm -q librbd1  # director-deployed (nova_libvirt before RHOSP 17.1)
sudo podman exec nova_virtqemud rpm -q --changelog librbd1 | grep 2216186   # an RHCS build with the fix
rpm -q librbd1  ||  dpkg -l librbd1             # a plain host, a community cloud
```

The checks guard at run time: every pre-copy pass of a tracked disk is a `checked` pass, which counts the chunks that
changed outside the extents; a miss turns tracking off for that disk and raises `EXTENT_TRACKING_MISSED`. An image
whose fast-diff feature is off or whose map is invalid cannot be diffed by the metadata-only user (it would list every
data object, which that user may not read): its query fails and the disk scans in full, `query_failed` (LAB-CE03,
2026-12-15). With `profile rbd-read-only` it diffs, one request per object - slower, correct. `rbd feature enable
<pool>/volume-<id> object-map fast-diff` and `rbd object-map rebuild` make it diff from the map again (SDD §28.4).

### 7.4 Notifications: the relay, Slack, a webhook receiver and the egress (0.5.0)

Seamless tells people what happens to their VMs (SDD §24, FR-48–FR-51). An admin keeps a catalog of channels on the
**Notifications** page (Activity group): email through the installation's SMTP relay, Slack incoming webhooks, and
HTTPS webhooks signed as Standard Webhooks specify. An operator subscribes a channel to a plan on the plan's page
(**Notifications**, **Add subscription**); an admin subscribes one to every plan on the Notifications page. A
subscription's topics are `approval`, `downtime` and `problem` unless it asks for `outcome` and `progress` too. A
channel sends its messages one at a time, at least once and at most one a second, and drops a message whose event is
an hour old; no message ever delays a migration (SDD §24.6). A message names the VM, the plan, the phase, times and
the downtime, never a credential, an address or an error's text (Security.md §8.1).

**1. The SMTP relay** (email channels). The installation has one relay, which the control plane's environment
configures (SDD §15.1, §24.3); the client is Python's `smtplib`, over TLS alone:

| Variable | Default | Meaning |
|---|---|---|
| `SEAMLESS_SMTP_HOST`, `SEAMLESS_SMTP_FROM` | unset | the relay and the sender's address; while either is unset, an email channel cannot be added (422) and an existing one's messages fail with `no_relay` |
| `SEAMLESS_SMTP_PORT` | `587` | the relay's port |
| `SEAMLESS_SMTP_SECURITY` | `starttls` | or `tls`, implicit TLS on port 465, which RFC 8314 prefers. There is no plain-text mode: a relay that offers no STARTTLS fails the message (`no_starttls`) |
| `SEAMLESS_SMTP_CA_FILE` | unset | a CA file the relay's certificate is verified against instead of the system's CAs - a private CA, mounted into the container |
| `SEAMLESS_SMTP_SECRET` | unset | the name of a secret with the keys `username` and `password`, sent after TLS alone and read at each message; unset, the client does not authenticate and the relay admits the control plane by its address |
| `SEAMLESS_PUBLIC_URL` | unset | for every channel kind: the address people reach the dashboard at. A message ends with a link to its migration's or plan's page, ids alone and never a token; unset, it carries no link |

A relay that no longer takes a password is reached through one that admits the control plane by its address: 0.5.0
has no OAuth for SMTP, and Exchange Online turns basic SMTP authentication off by default at the end of 2026
(SDD §24.10, `TODO(LAB): confirm`).

On the **single host** the stack's `compose.yaml` hands the control plane only the variables it names, so these go
into the git-ignored override `deploy/compose/compose.local.yaml` (deploy/compose/README.md, "Using real clouds"),
which every later `up` and `restart` must load too:

```yaml
# deploy/compose/compose.local.yaml   (git-ignored)
services:
  seamless:
    environment:
      SEAMLESS_SMTP_HOST: smtp.example.com
      SEAMLESS_SMTP_FROM: seamless@example.com
      SEAMLESS_SMTP_PORT: "465"
      SEAMLESS_SMTP_SECURITY: tls
      SEAMLESS_SMTP_SECRET: smtp-relay              # leave it out when the relay admits this host by its address
      SEAMLESS_PUBLIC_URL: https://seamless.example.com
```

```bash
export SEAMLESS_EXTRA_COMPOSE_FILE=deploy/compose/compose.local.yaml   # keep it set: up and restart load it
scripts/seamless-ctl.sh docker up
```

The secret `smtp-relay` is two 0600 files in the `seamless-secrets` volume. Write them through the container, the
user and the password typed at prompts - the password unseen - and handed over on standard input, never on a command
line (`$C` as [deploy/compose/README.md](../deploy/compose/README.md) defines it; on macOS add
`--context colima-seamless` after `docker`):

```bash
read -r RELAY_USER && read -rs RELAY_PASSWORD
printf '%s\n%s\n' "$RELAY_USER" "$RELAY_PASSWORD" | $C exec -T seamless sh -c 'umask 077 &&
  d=/var/run/secrets/seamless/smtp-relay && mkdir -p "$d" && IFS= read -r u && IFS= read -r p &&
  printf %s "$u" > "$d/username" && printf %s "$p" > "$d/password"'
unset RELAY_USER RELAY_PASSWORD
```

On a **cluster** the variables go into the ConfigMap `seamless-config` (`deploy/openshift/configmap.yaml` for a
lasting change), which the control plane reads when it starts: `restart` after a change (section 4.4). The secret is
the Secret `seamless-smtp-relay`, labelled so that the store reads it - it reads no other Secret it did not write
(SDD §13.3). The pipeline creates it, and replaces it on a rotation (`kubectl` alike on Kubernetes):

```bash
d=$(mktemp -d) && read -r RELAY_USER && read -rs RELAY_PASSWORD &&
  (umask 077 && printf '%s' "$RELAY_USER" > "$d/username" && printf '%s' "$RELAY_PASSWORD" > "$d/password") &&
  unset RELAY_USER RELAY_PASSWORD
oc -n seamless-migrate create secret generic seamless-smtp-relay --from-file="$d/username" \
     --from-file="$d/password" --dry-run=client -o yaml \
  | oc label --local -f - seamless.io/provider-secret=true -o yaml | oc -n seamless-migrate apply -f -
rm -rf "$d"
scripts/seamless-ctl.sh openshift restart
```

**2. The egress.** On Kubernetes and OpenShift the NetworkPolicy `seamless-allow-egress-external`
(`deploy/openshift/networkpolicy.yaml`) opens TCP 587 and 465 towards addresses outside the cluster for the relay, and
443, which Slack and the webhook receivers use (SDD §17). A relay or a receiver on another port needs that port added
to the rule; one inside the cluster needs a rule of its own, since the external rule excepts the cluster's own
networks (as `configmap.yaml` says of an in-cluster agentmemory). Tighten `0.0.0.0/0` to the relay's and the
receivers' addresses where they are fixed (Security.md §8); Slack's are not. On the single host Compose's `frontend`
network restricts nothing: the host's firewall must let the control plane reach the relay's port and 443.

**3. A Slack channel.**

1. In Slack, add an incoming webhook for the Slack channel that should get the messages: a Slack app of the workspace
   with incoming webhooks turned on, and a webhook added for that channel. Slack fixes the channel, the name and the
   icon a webhook posts with, so one webhook is one channel of the catalog. Its URL is the credential: whoever holds it
   posts into that Slack channel, and Slack revokes a URL it finds published (Security.md C2-16).
2. On the Notifications page, **Add channel** with the kind Slack, then **Set secret** on its row and paste the URL.
   Nothing shows it again: no route returns it, and `channel.updated` records `"fields": ["secret"]` alone.
3. **Send test**: the outcome is `sent`, and the test message is in the Slack channel.
4. Subscribe it: on a plan's page, **Notifications**, **Add subscription** (an operator); for every plan, **Add
   every-plan subscription** on the Notifications page (an admin).

The same through the API, for automation: an admin's token in a header file in a private directory, and the URL typed
at a prompt that does not echo it, so neither reaches a command line or the shell's history (Security.md §7.2):

```bash
URL=https://seamless.apps.example.com           # the single host: http://127.0.0.1:8080
HEADER_FILE=$(mktemp -d)/auth                   # mktemp -d makes a 0700 directory
read -rs TOKEN && (umask 077 && printf 'Authorization: Bearer %s\n' "$TOKEN" > "$HEADER_FILE") && unset TOKEN
curl -sS -X POST "$URL/api/v1/notifications/channels" -H @"$HEADER_FILE" -H 'Content-Type: application/json' \
     -d '{"name": "ops-slack", "kind": "slack", "description": "Cutovers of the finance plans"}'
python3 -c 'import getpass, json; print(json.dumps({"url": getpass.getpass("Slack webhook URL: ").strip()}))' \
  | curl -sS -X PUT "$URL/api/v1/notifications/channels/ops-slack/secret" -H @"$HEADER_FILE" \
         -H 'Content-Type: application/json' --data-binary @-
curl -sS -X POST "$URL/api/v1/notifications/channels/ops-slack/test" -H @"$HEADER_FILE"    # {"outcome":"sent",...}
rm -rf "$(dirname "$HEADER_FILE")"              # done: the header file goes with its directory
```

**4. A webhook channel and its receiver.**

1. **Add channel** with the kind Webhook and the receiver's URL: `https://`, a host and no user information. Keep
   tokens out of the URL - the signature proves who sent the request -; the API shows the URL in full to an admin
   alone.
2. The signing key: **Set secret**, then **Generate key** makes one in the browser; **Copy key**, give it to the
   receiver, then **Save secret** - the dialog shows the key until it closes, and nothing shows it again. Or make one
   yourself, `whsec_` and the base64 of 24 to 64 random bytes, in a file only you can read; give the receiver the same
   key and write it, with `URL` and a `HEADER_FILE` made as in item 3:

   ```bash
   KEY_FILE=$(dirname "$HEADER_FILE")/signing.key
   (umask 077 && python3 -c 'import base64, secrets; print("whsec_" + base64.b64encode(secrets.token_bytes(32)).decode())' > "$KEY_FILE")
   python3 -c 'import json, sys; print(json.dumps({"signing_key": open(sys.argv[1]).read().strip()}))' "$KEY_FILE" \
     | curl -sS -X PUT "$URL/api/v1/notifications/channels/app-hook/secret" -H @"$HEADER_FILE" \
            -H 'Content-Type: application/json' --data-binary @-
   rm -rf "$(dirname "$HEADER_FILE")"         # the token's header file and the key file go with their directory
   ```

3. **What the receiver checks.** Each request is a POST with `Content-Type: application/json` and three headers:
   `webhook-id`, `webhook-timestamp` (the try's time in Unix seconds) and `webhook-signature`. A Standard Webhooks
   library makes the first two checks; the third is the receiver's own:
   * **The signature.** Take the body as it arrived, byte for byte, before any JSON parsing. Compute the HMAC-SHA256
     of `webhook-id`, a `.`, `webhook-timestamp`, a `.` and the body, keyed with the bytes the base64 after `whsec_`
     encodes; base64 it, and compare it in constant time with the value after `v1,` in `webhook-signature` (the header
     may carry several signatures, separated by spaces: one match is enough). Refuse the request otherwise.
   * **The timestamp.** Refuse a `webhook-timestamp` far from the receiver's own clock: a replayed request is old.
     Each try is signed anew with its own time, so a retry passes.
   * **The id.** Answer 2xx to a `webhook-id` already accepted, and do nothing more with it: the id, `<channel>_<seq>`
     (`_2` after it when one event made two messages), is the same on every try and after a restart of the control
     plane (SDD §24.6). Keep the ids longer than a copy can arrive - a message is not sent once its event is an hour
     old, and its tries take minutes more -: two hours is enough.

   Answer with a 2xx within 15 s and do the work afterwards: at 15 s the control plane gives the try up and tries
   again. 408, 429 and a 5xx are tried again, a `Retry-After` of up to 300 s honoured; any other 4xx, 410 included,
   and a 3xx fail the message for good - no redirect is followed. The body is the Standard Webhooks payload,
   `{"type": "<the trigger>", "timestamp": "<the event's time>", "data": {...}}`, `type` a trigger such as
   `downtime.started` and `data` holding `title`, `lines`, `link`, `topic`, `event_seq`, `event_kind`, `plan_id`,
   `plan_name`, `wave_id`, `wave_name`, `migration_id`, `vm_name`, `strategy`, `phase`, `downtime_s`, `estimate_s`
   and `slo_s` (SDD §24.5). A receiver is also the way to a service Seamless does not speak - Microsoft Teams, a
   paging service: it turns the verified document into that service's call.
4. **Send test**, then subscribe the channel as in item 3.

A channel's secret made outside the control plane works under the channel's own name: the file `url` or
`signing_key` in the directory `notify-<name>` of the `seamless-secrets` volume, or on a cluster the Secret
`seamless-notify-<name>` with that key, labelled `seamless.io/provider-secret: "true"` as above, or the variables
`SEAMLESS_SECRET_NOTIFY_<NAME>_URL` or `SEAMLESS_SECRET_NOTIFY_<NAME>_SIGNING_KEY` in the control plane's environment (the
name upper-cased, every other character `_`), read after the files and the store (SDD §13.3, §24.3; since PR #151).

**5. Rotating a channel's secret.** The control plane reads a channel's secret at every try, so a new one takes
effect at the next try, with no restart (SDD §24.3).

* **A Slack webhook:** add a new webhook for the same Slack channel, set it (**Set secret**, or the `PUT` of item 3),
  **Send test**, then remove the old webhook in the Slack app's incoming webhooks, which revokes its URL. A URL that
  leaked goes first (Security.md §13.2, playbook I): until the new one is set, the channel's messages fail at once
  (`no_service`) and are recorded so.
* **A signing key:** let the receiver accept a signature made with either the old or the new key, set the new one,
  **Send test**, and drop the old key at the receiver a minute later: only a request already in flight carries it.
* **The relay's credential:** make the new password at the relay - or, better, a new relay user -, write the secret
  `SEAMLESS_SMTP_SECRET` names again (item 1's commands), **Send test** on an email channel, then retire the old one.
  A message the relay refuses meanwhile fails for good (`535`).
* **Deleting a channel** deletes the secret the store wrote for it; when the store could not, `channel.deleted` says
  so (`secret_left`): remove it by hand - the directory `notify-<name>` in the `seamless-secrets` volume, or the
  Secret `seamless-notify-<name>`.

**6. Watching delivery.** The Notifications page shows each channel's state: its last outcome with the time and the
reason, and its failures in a row (`GET /api/v1/notifications/channels`, each channel's `cursor`). The Events page
lists one `notification.sent` or `notification.failed` per message, with its channel, trigger, key, tries and reason -
never the URL, a recipient or the body. `/metrics` counts them as `seamless_notifications_total{kind,outcome}`: alert
on `increase(seamless_notifications_total{outcome="failed"}[15m]) > 0`. **Disable** stops a channel while its
receiver is down for maintenance: the channel skips the events meanwhile, and **Enable** sends again from then on.

| Reason | Meaning and fix |
|---|---|
| `no_relay` | `SEAMLESS_SMTP_HOST` or `SEAMLESS_SMTP_FROM` is unset (item 1). |
| `no_starttls` | The relay offered no STARTTLS on that port, and nothing was sent: turn STARTTLS on at the relay, or use `tls` on 465. |
| `tls_error` | The TLS session with the relay failed, most often on a certificate the system's CAs do not verify: give its CA in `SEAMLESS_SMTP_CA_FILE`, and check that `SEAMLESS_SMTP_HOST` is a name the certificate holds. Tried again. |
| an SMTP reply code: `451`, `530`, `535`, `550`, ... | The relay's reply: a 4yz is tried again, a 5yz is final. `530` and `535`: authentication required or refused - check the secret `SEAMLESS_SMTP_SECRET` names; `550`, `553`, `554`: the relay refuses the sender or every recipient. A message the relay accepted for some recipients is sent, and counts the others as `refused`. |
| `no_secret` | A Slack channel whose secret is missing or whose `url` does not begin with `https://hooks.slack.com/services/`, or a webhook channel without a `signing_key` of `whsec_` and base64: set it (item 3 or 4). Nothing was sent. |
| `no_service`, `channel_not_found`, `channel_is_archived`, `invalid_payload`, another 4xx (Slack) | The webhook was removed or revoked, its Slack channel archived or deleted, or the app removed: add a new webhook and set it (item 5). Final. |
| `redirect` | The receiver answered a 3xx: give the channel the URL the receiver answers at itself. Final. |
| `410`, another 4xx (a webhook) | The receiver refused the message - a signature it could not verify (its key is not the channel's), a timestamp its clock calls old. Final. |
| `429`, a 5xx, or an error's class: `ConnectError`, `ConnectTimeout`, `ReadTimeout`, `TimeoutError`, `ConnectionRefusedError`, ... | Tried 5 times over about 5 minutes, then failed: is the egress open (item 2), and the relay or the receiver up? |
| `expired` | Messages whose event was more than an hour old when their turn came - after an outage of the channel or of the control plane: one `notification.failed` counts them (`expired`) with their first and last `seq`. The channel goes on with the next. |

### 7.5 Project credentials: a Keystone user and an application credential per project (0.5.0)

Per-tenant credentials (SDD §27, FR-52) let one OpenStack or RHOSO provider hold, beside its own credential, an
application credential per Keystone project, and a plan act in its source and destination projects with them: the
work inside a project runs as that project, `member` in most cases, and the provider's own credential keeps the
cloud-wide and admin-only steps. Moving many tenants then takes one provider per cloud, not one per tenant. They are
**generally available in 0.5.0**: LAB-TC01–LAB-TC06 passed on 2026-12-15, from RHOSP 17.1 into RHOSO 18.0 and Kolla
2025.2 (QASuite §7.2, §13.1e). A plan that names no project runs as before, with the providers' own credentials; a
vCenter holds no project credential, and a plan from one names no project (SDD §27.9).

**Which credential acts** (SDD §27.5). A plan's source and destination credentials are the project credentials its
`source_project` and `destination_project` name, else the providers' own:

* **the plan's project credentials:** the inventory of its VMs and of both clouds; the pre-staging of networks,
  subnets, routers, security groups, keypairs and conversion hosts; every run of a `cold` or `warm` migration -
  pre-copy, sync, cutover, verification, rollback, a cancel's cleanup, finalize - and the source watch; the storage
  handover's destination half; the floating IP move, the Octavia member helper and the Designate swap;
* **the provider's own credential:** the provider check and its storage pools, Placement's GPU capacity, the flavor
  import at the destination, the storage handover's source half (by id), and the keep-address reservation for a
  `member` project, made for the project.

A project credential that is missing, failed its check or has expired is never replaced by the provider's own:
validation refuses the plan (400), and a step whose credential cannot sign in fails before it changes anything - a
cutover before it stops the source.

**The roles a project credential needs** (SDD §27.5, §27.7, §9.3):

| Role on the project | When |
|---|---|
| `member` | always: `PROJECT_CREDENTIAL_ROLE_MISSING` blocks a plan whose credential lacks it; a token lists the roles its roles imply, so `manager` and `admin` carry it (`TODO(LAB)`) |
| `load-balancer_member` | on both sides of a plan that maps Octavia pools (`network_cutover.lb_pools`): the member helper drains, joins and restores with it, and `PROJECT_CREDENTIAL_ROLE_MISSING` blocks without it |
| `service` (secure-RBAC), `advsvc` (legacy) | the destination's, for a VM whose port the cutover recreates, with its address or MAC, on another project's shared or external network: `NET_PORT_NOT_PERMITTED` judges it (Security.md C4-06) |
| `manager` (secure-RBAC) or `admin` | not needed: with one, the destination's credential reserves a kept floating IP address itself; without, the destination provider's own credential - which then needs `admin` - reserves it for the project |
| `admin` | the destination's, for a storage handover into the project - without it `storage_handover` is ineligible for the plan, the reason naming the project -, and for a VM on an external network that is not shared. A project credential with `admin` is no narrower than an admin one (Security.md C4-03) |

**1. A Keystone user per project** (owner decision 3; Security.md C4-04). An application credential acts as the user
who made it: Keystone's and Nova's logs name that user, and keypairs belong to users, so two project credentials of one
user share its keypairs - a key name two tenants use is one key there, which `DST_KEYPAIR_KEY_MISMATCH` blocks
(SDD §27.6). Give each project credential a user of its own, with roles on its project alone. As a cloud admin:

```bash
PROJECT=<the project id>               # openstack project show <project name> -f value -c id
DOMAIN=<the project domain name>       # Default, for one
openstack user create --domain "$DOMAIN" --password-prompt seamless-<project name>
openstack role add --user seamless-<project name> --user-domain "$DOMAIN" --project "$PROJECT" member
# each further role the table above names for the project's plans, for example:
openstack role add --user seamless-<project name> --user-domain "$DOMAIN" --project "$PROJECT" load-balancer_member
```

The user's password stays with you: Seamless takes no password for a project (SDD §27.8), and the API refuses one.

**2. The application credential.** Keystone lets a user make application credentials for itself alone, so sign in as
the new user, scoped to the project, and make one: restricted - as Keystone makes it unless `--unrestricted` is given,
which `PROJECT_CREDENTIAL_UNRESTRICTED` warns of -, with the roles it needs (one `--role` each; without `--role` it
takes all the user's roles on the project) and an expiry (`--expiration`; `PROJECT_CREDENTIAL_EXPIRING` warns 7 days
before it, item 5). Keystone shows the secret once. The password reaches `openstack` through its environment alone,
typed at a prompt that does not echo it, and the answer goes to a file only you can read (Security.md §7.2):

```bash
CRED=$(mktemp -d)/credential.json      # mktemp -d makes a 0700 directory
( unset OS_CLOUD && read -rs OS_PASSWORD && export OS_PASSWORD && umask 077 &&
  OS_AUTH_URL=<the provider auth URL> OS_IDENTITY_API_VERSION=3 OS_USERNAME=seamless-<project name> \
  OS_USER_DOMAIN_NAME="$DOMAIN" OS_PROJECT_ID="$PROJECT" \
  openstack application credential create seamless-<project name> --role member \
    --expiration 2027-01-31T00:00:00 -f json > "$CRED" )
# in a shell where no openrc set other OS_* variables; a private CA: add OS_CACERT=<its CA file>
```

**3. Writing it into Seamless** (admin; SDD §12, §13.3). On the **Providers** page, the provider's card, **Projects**:
**Add project credential** takes the project's id (1-64 letters, digits, `-` or `_`), the application credential's id
and its secret (its id and its secret, in the file above); **Save and check** writes them
(`PUT /api/v1/providers/{id}/projects/{project_id}/credentials`), clears the secret from the form whatever the answer,
then checks the provider and shows that project's entry: "Signed in to {project} with {roles}.", or why its check
failed - the credential stays written; **Check again** once the cause is fixed. The dashboard never shows the secret,
its secret's name or the application credential's id again, and no route returns a value. A project the provider
already holds a credential for gets the new one: that is a rotation (item 5). Remove the file then:
`rm -rf "$(dirname "$CRED")"`.

The same through the API, for automation, with `URL` and a `HEADER_FILE` made as in section 7.4, item 3:

```bash
PROVIDER=<the provider id>
python3 - "$CRED" <<'PY' | curl -sS -X PUT "$URL/api/v1/providers/$PROVIDER/projects/$PROJECT/credentials" \
    -H @"$HEADER_FILE" -H 'Content-Type: application/json' --data-binary @-
import json, sys
c = {k.lower(): v for k, v in json.load(open(sys.argv[1])).items()}   # whatever case the client names its keys in
print(json.dumps({"application_credential_id": c["id"], "application_credential_secret": c["secret"]}))
PY
curl -sS -X POST "$URL/api/v1/providers/$PROVIDER/check" -H @"$HEADER_FILE"   # signs in with each project credential
rm -rf "$(dirname "$CRED")"            # Keystone never shows the secret again; Seamless keeps it
```

The API refuses (422) a blank field, a password, an `auth_url` or an `interface`, a project id that is not 1-64
letters, digits, `-` or `_`, and a vCenter; it answers 409, writing nothing, when another project's credential holds the
secret's name (two project ids whose SHA-256 begin alike). A project credential signs in where the provider's own
credential does - its secret's `auth_url` or its `clouds.yaml` entry's, else the provider's endpoint - with that
entry's other settings: the same cloud, reached the same way, as another user (SDD §13.3). Each write is the event
`provider.credentials_updated` (Events), naming the provider, the project, the secret's name and the key names, never
a value; the secret lives in the secret store as `provider-{id}.project-<h>`, `<h>` the first 16 hex digits of the
SHA-256 of the project id (Security.md §7.1).

**4. Reading the check.** The provider check - the card's **Check**, `POST /api/v1/providers/{id}/check`, and the Add
dialog's - signs in with each project credential once, after the provider's own credential, and a validation's check
with the plan's project credentials alone; one project's failure fails neither the provider's status nor another
project's entry (SDD §10, "The check of project credentials"). `GET /api/v1/providers/{id}` reports them in
`capabilities.projects`, by project id, and the provider credential's own project in `capabilities.project` (`id`,
`name`, `domain`), which the card shows as "Own credential: {name} ({id})":

| `capabilities.projects.<project id>` | On the card | Look for |
|---|---|---|
| `status`, `message` | "Checked" with its time; "Check failed" with the message; "Not checked since written" while no check read it since its write | `ok`. An `error` names an HTTP status or a failure's kind, never Keystone's words or a value: Keystone refused the sign-in - the credential expired or was deleted, or its user lost the role (SDD §27.8) -, the token's project is another one - the credential is another project's: write the right one -, or its record could not be read, so its expiry is unknown. An `ok` entry's message reports the project's conversion host found replaced or not found (section 7.2) |
| `project_name`, `domain` | the project's name, above its id | the project you meant |
| `user_id` | - | the project's own user (item 1) |
| `roles` | "Roles: member, ..." | what the table above asks of the project's plans |
| `restricted` | "Restricted", or "Unrestricted: it may create application credentials and trusts" in the warning tone | `true` |
| `expires_at` | "Never expires", "Expires {time}" - ", within 7 days" in the warning tone - or "Expired {time}" | later than the windows of the project's plans |
| `checked_at` | the time beside "Checked" | later than the credential's write ("Written 3 days ago") |

**5. Rotating it** (Security.md §7.1). Before it expires, on staff change or on suspicion: make a new application
credential for the same user and project (item 2), write it for the same project (item 3) - the next step of every
plan signs in with it -, check the provider (the dialog does), and only then delete the old one in Keystone, as the
project's user: `openstack application credential delete <old name or id>`. Meanwhile:

* validation warns with `PROJECT_CREDENTIAL_EXPIRING` of a credential that expires within 7 days or before the plan's
  `cutover_window` ends, and refuses (400) a plan whose credential is missing, has expired or failed its check;
* the cutover gate holds a cutover (SDD §5.4 rule 6) while a credential its cutover or a rollback would act with
  expires within 24 hours, was written since the provider's last check, or failed that check. The source keeps
  running - a warm migration keeps its keep-warm passes -, and the migration page names each such credential, its
  project, provider and side, with what releases it: a check of the provider, or a new credential and then a check;
* a step whose credential Keystone rejects fails before it changes anything, for good: never retried, never with the
  provider's own credential - write a new credential, check, then retry the migration. A Keystone that cannot be
  reached, or answers 5xx, is a transient failure, retried (SDD §7.1).

**6. The plan's projects.** In the plan form (**New plan**, or **Edit plan**), the **Project pair** of an OpenStack or
RHOSO source offers a **Source project** and a **Destination project**: the provider's own credential's project first
("Its own credential's project: {name} ({id})", sent as none), then each project its provider holds a credential for.
Through the API they are the plan's `source_project` and `destination_project`, project ids, null for the provider's
own credential (`POST /api/v1/plans`, `PATCH /api/v1/plans/{id}`, `seamless plan apply`); both are refused (422) for a
VMware source. The plan's VMs land in its destination project. Validation refuses (400) a plan

* whose project credential is missing, failed its check or has expired, naming the provider and the project;
* whose VMs are not all of its source project, naming each project with its VM count: one project pair per plan
  (owner decision 7), so a plan per tenant;
* that names a project on a side whose conversion host is an existing one (`conversion_host.manage: false`), which
  serves its provider's own project alone: a plan with a project deploys its own conversion hosts there (section 7.2,
  "A project's conversion host").

A change of either project is refused (409) while a migration of the plan is in flight or `failed`, since a rollback
acts with its attempt's credentials: roll it back or cancel it first. The **Inventory**'s **Project credential**
select, beside **Provider**, reads a provider's VMs, or a destination's view, with a project's credential
(`GET /api/v1/providers/{id}/inventory?project=<project id>`): the source project's VMs are those its plan may take.

**7. Deleting it.** The credential's **Delete** on the card (admin; the project's id typed to confirm), or
`DELETE /api/v1/providers/{id}/projects/{project_id}/credentials`, deletes the secret, then the entry - and the pin of
the project's conversion host with it (section 7.2). It is unavailable (409) while a plan needs the project: one that
names it on that side and is neither completed nor cancelled, or a completed one with VMs not finalized, rolled back or
cancelled, each plan named. A secret store that cannot delete the secret answers 503 and keeps the entry: send the
deletion again. The event `provider.credentials_updated` says `deleted`. Nothing changes in the cloud: delete the
application credential in Keystone too (item 5). Deleting the provider deletes every project credential's secret with
it.

---

### 7.6 The caller's address behind a reverse proxy (pentest 2026-11-19, P2)

Behind an ingress controller every request reaches the control plane from the controller's pod. Unless the control
plane is told to trust that hop, the audit trail (`auth.denied`'s `client`) and the authentication lockout
(`SEAMLESS_AUTH_LOCKOUT_PER_MINUTE`, per address) see one address for every caller: forensics name the proxy, and the
lockout either never counts anyone or locks everyone out together. Two settings, both the deployment's:

1. **The control plane trusts the proxy's hop.** Set `FORWARDED_ALLOW_IPS` on the `seamless` container to the
   addresses the ingress controller's pods connect from - a CIDR, comma-separated for several, **never `*`**: uvicorn
   (started with `proxy_headers`) then takes the caller's address from `X-Forwarded-For`, and only from those peers.
   Any other peer's header is ignored. `deploy/openshift/deployment.yaml` carries the variable commented; the HA
   component sets it to the pod network (§4.7). A server started without it on a non-loopback address logs a warning
   at start.

   | Ingress | `FORWARDED_ALLOW_IPS` |
   |---|---|
   | Traefik on k3s (the bundled one) | the pod network, `10.42.0.0/16` by default - or the Traefik pods' addresses |
   | ingress-nginx | the controller pods' network |
   | OpenShift router | the router pods' addresses (host network: the nodes') |

2. **The proxy itself sees the caller.** Behind a cloud load balancer the proxy must be given the real address, or
   it forwards the load balancer's. One of:
   * the proxy's Service with `externalTrafficPolicy: Local` (the source address is kept; no extra hop);
   * PROXY protocol on the load balancer (an AWS NLB target group attribute) and on the proxy - Traefik:
     `--entryPoints.websecure.proxyProtocol.trustedIPs=<the load balancer's CIDR>`;
   * a load balancer that writes `X-Forwarded-For` (an ALB), trusted on the proxy - Traefik:
     `--entryPoints.websecure.forwardedHeaders.trustedIPs=<the load balancer's CIDR>`.

   On k3s the bundled Traefik is configured with a `HelmChartConfig` (`kube-system/traefik`): `service.spec.
   externalTrafficPolicy: Local`, or the `additionalArguments` above.

Check it: send one request with a wrong token from a known address, then read the newest `auth.denied` event as an
admin (`GET /api/v1/events?kind=auth.denied&limit=1`): its `client` is that address, not the proxy's.

The lockout: `SEAMLESS_AUTH_LOCKOUT_PER_MINUTE` failed bearer authentications (default 60) from one address within
a minute answer that address's further failures with 429 for the rest of the minute; a valid bootstrap-file token
always passes. Tokens are `smg_` and 32 random bytes (256 bits).

### 7.7 The destination guard: where the control plane connects (pentest 2026-11-19, P3)

The control plane connects only where SDD §13.5 allows. A provider's endpoint, the endpoints its Keystone catalog
names, a brought conversion host's address, a webhook hook's and a webhook channel's URL are refused when they are a
loopback or link-local address (the metadata service), a name of the cluster's DNS, or inside
`SEAMLESS_EGRESS_DENY_CIDRS`.

* **Set `SEAMLESS_EGRESS_DENY_CIDRS` to the cluster's pod and service networks.** The overlays set the defaults beside
  the NetworkPolicies' ranges (`deploy/openshift/configmap.yaml`: `10.128.0.0/14,172.30.0.0/16`; `deploy/kubernetes`:
  `10.244.0.0/16,10.96.0.0/12`). k3s: `10.42.0.0/16,10.43.0.0/16`. On Compose it is empty.
* **Optional: `SEAMLESS_EGRESS_ALLOW_PRIVATE_CIDRS`**, the networks your clouds, conversion hosts and receivers are
  in. Unset, every private network is allowed (an on-premises OpenStack lives there); set, a private address outside
  it is refused.
* A refusal reads "destination not allowed: {host} …" - in the 422 of a save, in a provider's `status_message`, as a
  hook's failure, as a channel's `destination_not_allowed`. A cloud inside a denied range - one that runs in the same
  cluster - needs its range taken out of `SEAMLESS_EGRESS_DENY_CIDRS`, and an egress rule (the NetworkPolicy stays the
  second layer).
* **A plan's verification port other than the NetworkPolicy's** - TCP 8080 for a web VM, an application probe's -
  needs its own port in `seamless-allow-egress-external` and in `SEAMLESS_VERIFY_EGRESS_PORTS` (the ConfigMap lists
  each TCP port that policy opens). Validation warns of a verification port outside it (`VERIFY_PORT_BLOCKED`, SDD
  §9.3): blocked, its check times out and fails the verification, and `auto_rollback` rolls the VM back (lab finding
  #20). On Compose it is empty and judges no port.
* A provider check ends within `SEAMLESS_PROVIDER_CHECK_TIMEOUT_S` (30 s). A large cloud whose check needs longer:
  raise it; `0` leaves the bound to the provider call's.
* Plain `http://` for a **new or changed** endpoint needs `allow_plain_http: true` (the provider dialog's "Allow plain
  HTTP for this endpoint"). A provider stored before keeps working.

### 7.8 After upgrading to the build with the pentest fixes of 2026-11-19

* **Rotate every webhook hook's bearer token** (`PUT /hooks/{name}/secret`, or the Hooks page's Bearer token): before,
  the name of a hook's secret - or a token typed in its place - was answered to every role. At its first start the
  control plane copies each hook's token to the secret `hook-{name}` and drops the old name; a hook whose old name
  held no token logs "named a secret that holds no token" and needs its token set. The secret store must be writable
  (`SEAMLESS_SECRET_STORE`, §13.3 of the SDD); until it is, the hook keeps reading the secret it named.
* Set `FORWARDED_ALLOW_IPS` (§7.6) and `SEAMLESS_EGRESS_DENY_CIDRS` (§7.7).
* `GET /api/v1/health` and `/ready` answer `{"status": …}` alone without a token; probes that read only the status
  code need no change. The full report is `GET /api/v1/health/detail` (viewer), which `seamless-ctl.sh status` reads
  with `--token-file`.
* Not in the code: restrict SSH (port 22) on the hosts to the administrators' addresses or a VPN, or use a session
  manager; run a stable release, not a release candidate.

### 7.9 A storage handover on one Ceph cluster: the destination's Ceph user (lab finding #27)

A storage handover (SDD §7.3) copies no data. The destination's Cinder manages the source's RBD image in place, with
the Ceph user of its own backend (its `rbd_user`). A volume Cinder created from a Glance image on the same cluster is
a copy-on-write clone of that image: `rbd info volumes/volume-<id>` shows `parent: images/<image id>@snap`. librbd
opens the parent to open the clone, so the destination's user must also read the source's Glance pool. Run this on a
monitor (on a director-deployed RHOSP 17.1, `sudo cephadm shell` on a controller):

```bash
USER=client.<the destination backend's rbd_user>
ceph auth get "$USER" | grep caps          # the caps it has now: keep every one, its network limit too
ceph auth caps "$USER" mon "profile rbd network $HOST/32" \
  osd "profile rbd pool=volumes network $HOST/32, profile rbd-read-only pool=images network $HOST/32"
```

`ceph auth caps` replaces every cap of the user: give it the ones it had (above, `volumes` and a `network` limit of
the destination's storage address `$HOST`) plus the parent's pool. `profile rbd-read-only` reads every image of that
pool, every tenant's included.

Without it, the cutover fails and its rollback brings the VM back at the source. The destination's manage ends in
`error`, and its cinder-volume log shows `rbd.PermissionError: [errno 1] RBD permission error (error opening image
b'volume-<id>' at snapshot None)` in `manage_existing_get_size`. On RHOSO: `oc -n openstack logs
cinder-volume-<backend>-0 -c cinder-volume`. The rollback, automatic or asked, manages each volume back under the name
its object holds (SDD §7.3; the 0.5.0 release candidates managed back a name the failed manage never created, lab
finding #28, and stayed `failed` until asked again on a fixed build). The control plane never talks to Ceph, so the
validation cannot see a clone or these caps.

A clone keeps its parent after the handover:
- The source's Glance cannot delete the image while the clone exists: the image's snapshot is protected, and Glance
  answers that the image is in use.
- The parent's pool must stay as long as the volume does: decommissioning the source cloud keeps its Glance pool.
- To cut the link instead, flatten the volume before the cutover: `rbd flatten volumes/volume-<id>` copies the
  parent's data into the volume (it takes the image's size in space and some time, and runs while the VM runs). A
  flattened volume has no parent, and the destination's user needs no cap on `images` for it.

The lab confirmed both sides (RHOSP 17.1 with RHCS 6, RHOSO 18.0 sharing its `volumes` pool, 2026-12-14, D-10):
with RHOSO's user at `profile rbd pool=volumes` and a `network` limit, RHOSO's manage of a clone of `images` ended in
`error` (run 2); with `profile rbd-read-only pool=images` added under the same limit, RHOSO managed it (run 3).

## 8. Runbooks: what a migration leaves to the operator

A migration moves a VM: its server, disks and ports and, as its plan asks, its floating IPs with their addresses, its
DNS record and its Octavia memberships (SDD §23). Four things around the VM stay the operator's (SDD §23.2): the Heat
stack that created it, the Octavia load balancer it serves behind, the Designate zone that holds its names and the
Manila shares it mounts. The pre-flight names the first two - `SRC_VM_HEAT_STACK`, `SRC_VM_AUTOSCALED`,
`SRC_VM_HEAT_UNKNOWN`, `SRC_VM_LB_MEMBER`, `SRC_VM_LB_UNKNOWN` and `MAP_LB_POOL_INCOMPATIBLE` (SDD §9.3) - and their
remediations point here. Like the network cut-over, these runbooks have not yet run on the lab's clouds: the LAB-NET
cases run those for Heat stacks, Octavia load balancers and Designate zones (QASuite §7.2, SDD §23.10), and no lab
case runs the one for Manila shares yet.

Each command runs with a credential of the cloud it names - the source's or the destination's - and `<...>` marks
what you fill in.

### 8.1 Heat stacks

Seamless moves the server, never its stack: Heat's stack abandon and adopt are a preview its convergence engine does
not support, and running the template again would create a second server (SDD §23.2). After the cutover the source
stack still describes the server, and two things can bring that server back: a stack update, which may recreate it,
and an autoscaling group, which may replace it - a second live copy of the VM.

1. **Find the VM's stack** when the pre-flight could not read Heat (`SRC_VM_HEAT_UNKNOWN`), with a credential whose
   role Heat's policy lets list the project's stacks and their resources:

   ```bash
   openstack stack list -f value -c 'Stack Name'
   # in each stack and its nested stacks: the resource whose physical resource is the VM's server
   openstack stack resource list -n 5 --filter physical_resource_id=<server-id> <stack>
   # the stack's autoscaling groups: a group's physical resource is the nested stack of its members
   openstack stack resource list -n 5 --filter type=OS::Heat::AutoScalingGroup <stack>
   ```

   The VM is a group's member (`SRC_VM_AUTOSCALED`) when the stack its server's resource is listed in is the group's
   nested stack, or one nested below it.

2. **Suspend the group's scaling** before the plan validates again: disable each alarm that signals one of the
   group's scaling policies - the stack's `OS::Aodh::*` resources whose alarm actions name a policy's signal URL; the
   alarm's id is the resource's physical resource id - and send the policies no signal yourself:

   ```bash
   openstack stack resource list -n 5 <stack>
   openstack alarm update --enabled False <alarm-id>
   ```

   Then acknowledge `SRC_VM_AUTOSCALED` for the VM in the plan (`acknowledged_findings`, SDD §4.2) and validate: the
   finding stays, as a warning that says the plan acknowledges it.

3. **Until the VM is finalized**, run no stack update at the source: an update may recreate the server, and a
   rollback starts the source server as it was.

4. **After the finalize**, keep the alarms disabled while a member of the group still has to move. Once the
   application has moved whole - every VM of the stack finalized, its other resources migrated or no longer needed -
   delete the source stack:

   ```bash
   openstack stack resource list -n 5 <stack>     # what the delete removes
   openstack stack delete <stack>
   ```

   A stack delete deletes every physical resource the stack still manages, unless the resource's `deletion_policy`
   is `Retain` (Heat's default is `Delete`). When part of the stack stays at the source for good, change its
   template so that it no longer holds the migrated server, update the stack - only once the VM is finalized -, and
   then enable the alarms again (`openstack alarm update --enabled True <alarm-id>`).

5. **At the destination**, a stack that should record the migrated server names it with `external_id`: Heat neither
   builds, manages nor deletes such a resource, and the attribute cannot be updated (Heat's template guide,
   *Resources*), so the stack never recreates what Seamless created. New resources of the application - an
   autoscaling group for its new members, say - go into that stack as usual.

### 8.2 Octavia load balancers

Seamless creates no load balancer and reads no TLS key: the destination's load balancer, its listeners, pools and
health monitors are the operator's, and so are the certificates its listeners use (SDD §23.7). What Seamless moves,
when the plan maps the VM's pool, is the VM's membership (SDD §8.5, the member helper).

1. **Read the source's load balancer**, its listeners, pools, members and health monitors in one tree:

   ```bash
   openstack loadbalancer status show <source-lb>
   openstack loadbalancer listener show <listener>     # protocol, port, TLS container references
   openstack loadbalancer pool show <pool>             # algorithm, session persistence
   ```

   When the pre-flight could not read Octavia (`SRC_VM_LB_UNKNOWN`), check the memberships yourself: the VM is a
   member of a pool when one of the pool's member addresses is one of its fixed IPs
   (`openstack loadbalancer member list <pool>`, `openstack server show -c addresses <server>`).

2. **Create the destination's load balancer** before the plan validates, with a listener, a pool and a health monitor
   for each source pool. Its provider must serve what the pool uses: the OVN provider serves TCP, UDP and SCTP with
   the `SOURCE_IP_PORT` algorithm, TCP, UDP-CONNECT and SCTP health monitors and no session persistence, so HTTP, TLS
   termination or session persistence needs an amphora load balancer (`MAP_LB_POOL_INCOMPATIBLE` names what the
   mapped pool's provider lacks). A TLS-terminating listener needs its certificate in the destination's key manager:
   store it there from your own copy and reference it from the listener.

3. **Map each source pool** to its destination pool in the plan (`network_cutover.lb_pools`: the source pool's id to
   the destination pool's id, SDD §4.2). The helper then drains the VM's source member before the source stops,
   joins the VM to the destination pool after its verification, and on a rollback deletes that member and enables the
   source member again; each step is on the migration's timeline (SDD §8.5).

4. **A pool the plan does not map** moves by hand, in the same order:

   ```bash
   # before the cutover, at the source: no new connection to the VM's member
   openstack loadbalancer member set --disable <source-pool> <source-member>
   # after the verification, at the destination: the VM's address there, on the member's port
   openstack loadbalancer member create --address <address> --protocol-port <port> --subnet-id <subnet> <destination-pool>
   # on a rollback: the reverse
   openstack loadbalancer member delete <destination-pool> <destination-member>
   openstack loadbalancer member set --enable <source-pool> <source-member>
   ```

5. **Send the clients to the destination's load balancer** once its pools have members. A DNS name moves to its VIP's
   address - a plan's DNS target swaps a VM's own record (SDD §23.5); a service's name you swap yourself, or with a
   hook. A floating IP on the source VIP can keep its address as a VM's does (SDD §8.3), by hand and with both clouds
   on one external network: reserve the address at the destination, disassociate it at the source, associate it
   with the destination VIP's port. Creating a floating IP with a given address needs a role Neutron's policy grants
   it (admin by default):

   ```bash
   openstack floating ip create --floating-ip-address <address> <external-network>   # destination
   openstack floating ip unset --port <source-floating-ip>                             # source
   openstack floating ip set --port <vip-port> <destination-floating-ip>               # destination
   ```

6. **After the finalize** the drained source member stays, as the source's load balancer is the operator's (SDD §8.5):
   delete the member, and the source's load balancer once nothing uses it:

   ```bash
   openstack loadbalancer member delete <source-pool> <source-member>
   openstack loadbalancer delete --cascade <source-lb>
   ```

### 8.3 Designate zones

A plan's Designate DNS target is reached with the destination provider's credential (SDD §23.5), so the target's
zone must be in the destination's Designate, in that credential's project, before the swap runs; Neutron's DNS
integration at the destination needs the zone there too (`DST_DNS_INTEGRATION_MISSING`). When the zone lives in the
source's Designate, move it before the window. A zone transfer request moves a zone between the projects of one
Designate, never to another cloud; between clouds the zone file moves:

1. Lower the TTLs of the zone's records and of its delegation well before, so that the change of name servers takes
   effect fast.
2. Export the zone at the source and import it at the destination:

   ```bash
   openstack zone export create <zone>                                # source: the export's id
   openstack zone export showfile <export-id> -f value > zone.txt     # source
   openstack zone import create zone.txt                              # destination
   openstack zone import show <import-id>                             # destination: until it is COMPLETE
   ```

3. Delegate the zone to the destination's name servers at its parent - the parent zone's NS records, or the
   registrar - as the destination lists them:

   ```bash
   openstack recordset list --type NS <zone>                          # destination
   ```

4. Until the parent's NS TTL has run out, both clouds answer for the zone: make each change in both, or in neither.
   Then run the plan's window - its swaps write to the destination's copy - and delete the source's:

   ```bash
   openstack zone delete <zone>                                       # source
   ```

A zone whose authoritative server is not Designate - BIND, or another server that takes RFC 2136 updates - needs no
move: its DNS target is an `rfc2136` one, with the server and a TSIG key (SDD §8.4).

### 8.4 Manila shares

Seamless moves no share: a VM's NFS or CephFS mount stays as the guest has it (SDD §23.2). Manila's own share
migration and replication move a share within one Manila - to another pool or back end, another availability zone -,
not to another cloud. Choose, per share, before the window:

* **Keep the share where it is**, when the migrated VM reaches its export from the destination's network - a storage
  network both clouds route to. An NFS share's access rules name client addresses: when the VM's address changes,
  allow the new one before the window, and remove the old one after the finalize:

  ```bash
  openstack share access create <share> ip <new-address> --access-level rw    # the share's cloud
  openstack share access list <share>
  openstack share access delete <share> <access-id>
  ```

* **Move the data** to a share at the destination: create it, allow the VM's new address, and copy from a host that
  mounts both shares - a first pass while the VM runs, the last once its source has stopped, inside the downtime,
  where a `post_create` hook runs with its timeout counting in the estimate (SDD §23.3, §9.1). Nothing may write to
  either share between the stop and the end of the last pass:

  ```bash
  openstack share create NFS <size-gib> --name <name> --share-type <type>      # destination; --share-network if its type needs one
  openstack share access create <share> ip <address> --access-level rw         # destination
  openstack share export location list <share>                                 # destination: the new export
  rsync -aH --numeric-ids --delete /mnt/source-share/ /mnt/destination-share/  # the copy host, each pass
  ```

  Point the guest's mount - its `/etc/fstab` or automount map - at the new export location, and let the guest mount
  it only once the last pass is done, by hand or with a playbook hook; delete the source share after the finalize
  (`openstack share delete <share>`).
