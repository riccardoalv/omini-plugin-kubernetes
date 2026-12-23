# omini-plugin-kubernetes

[Omini](https://github.com/riccardoalv/omini) plugin for **Kubernetes** (k3s, kubeadm, and other clusters): it reads the API server with a **read-only ServiceAccount token** and reports each **node** as the machine it runs on, every **pod under the node that runs it** (like the Docker plugin's containers), and each Service an **Ingress** or a **Traefik IngressRoute** publishes as an **app under the pods that serve it**, with its host names and URLs.

It reads with `GET` requests only, through a ClusterRole that can only `get` and `list`: it never creates, changes, deletes, executes or reads logs or Secrets.

Needs **Omini 1.12 or later** (it links pods to their node and apps to their pods by key, `Neighbor.remote_key`, which came with container networks).

> **Experimental.** Built from the Kubernetes API documentation and tested against answers shaped like a k3s v1.31 cluster's (anonymized), not against a live cluster yet. Reports from real clusters are welcome.

## What it reads

| Data | Used for |
|---|---|
| Nodes: name, addresses, roles, capacity, conditions, OS image, kubelet and runtime versions (`/api/v1/nodes`) | One device per node, merged with the machine already on the map |
| Pods: namespace, owner, node, phase, containers, images, ports, readiness, restarts, pod IP (`/api/v1/pods`) | One device per pod, under its node |
| Services: type, ports, selector, load balancer addresses (`/api/v1/services`) | From an Ingress to its pods; LoadBalancer ports |
| EndpointSlices: the pods behind each Service, and their ports (`/apis/discovery.k8s.io/v1/endpointslices`) | Which pods serve an Ingress |
| Ingresses: hosts, paths, backends, TLS (`/apis/networking.k8s.io/v1/ingresses`) | Apps |
| Traefik IngressRoutes: `Host()` rules, services, entry points, TLS (`/apis/traefik.io/v1alpha1/ingressroutes` and the older `/apis/traefik.containo.us/v1alpha1/ingressroutes`) | Apps |

Only the API version (`/version`, readable by any account) and the nodes are essential; the rest is read when the token may and the cluster has it. A cluster without Traefik's CRDs answers 404 for IngressRoutes: they are skipped quietly.

### Nodes

Each node is a device keyed `k8s:node:<name>` with the role `server`, reported at its **InternalIP** (IPv4 first; its other InternalIPs and ExternalIPs among its addresses). Kubernetes exposes no MAC address (the flannel `VtepMAC` annotation is a VXLAN interface's, not the machine's), so Omini merges the node **by its address** into the machine its network scan, Proxmox or another integration already shows: one machine, one node. It reports:

- `os_version`: the OS image (`Ubuntu 24.04.1 LTS`); `cpu_count` and `mem_total_bytes`: its capacity.
- A service **kubelet**, running when the node is `Ready`, described as `v1.31.4+k3s1 · control-plane, etcd, master · containerd://1.7.23-k3s2 · kernel 6.8.0-49-generic`. A node that is not ready says `not ready` or `status unknown` (the kubelet stopped reporting); memory, disk or PID pressure and a cordoned node are added (`· worker · disk pressure ·`).

### Pods

Each pod is a device (`Kubernetes pod`) hung **under the node that runs it** by a link of protocol `other` naming the node's key, with `container`: the pod's name (`grafana-6d8f7b9c5d-q4r7t`), its first container's image, its namespace as the stack, and its state as `kubectl get pods` shows it (`running`, `pending`, `CrashLoopBackOff`, `ImagePullBackOff`, `terminating`...). Each container is a service of the pod: `docker.io/grafana/grafana:11.4.0 · ready · 10.42.1.6`, with its restarts and the last reason (`14 restarts (last: Error)`), running while the container runs.

| Pod | Reported |
|---|---|
| Of a Deployment | Keyed and named after the Deployment (`k8s:pod:monitoring/grafana`, `grafana`), so a rollout or a restart keeps the same device; a second replica is `grafana.2` (`#2`) |
| Of a DaemonSet | One per node: `k8s:pod:<namespace>/<daemonset>@<node>` |
| Of a StatefulSet, or a static or bare pod | By its own (stable) name |
| Completed (a Job's, or any that succeeded), a failed Job's, or evicted | Left out |
| Pending, on no node yet | Left out (counted in the connection test) |

The **pod IP** is shown in its containers' descriptions only, never as the pod's address: like a Docker bridge address it is private to the cluster (`10.42.x.x` on every k3s cluster), and a pod on the host network has its node's address, so either would merge unrelated devices. A pod therefore has no address of its own on the map: it is drawn as a container under its node.

**System pods** (the `kube-system` namespace: CoreDNS, Traefik, the metrics server, k3s's ServiceLB and local-path provisioner) are shown by default, since they are part of what runs on the machine; turn **Show system pods** off to draw only your own namespaces' pods (and the apps they serve).

### Ports on the node

A pod that publishes ports on its node is the app Omini's network scan finds there, as a Docker container that publishes a port is:

| Pod | Its ports |
|---|---|
| With a `hostPort` | `hostPort` → its `containerPort` |
| On the host network (`hostNetwork: true`) | Every container port, on the node's address |
| Behind a **LoadBalancer** Service with addresses (k3s's ServiceLB: every node) | The Service's ports → their target ports, on the load balancer's addresses besides its node's (as a Swarm service through its routing mesh) |

k3s's ServiceLB pods (`svclb-*`, label `svccontroller.k3s.cattle.io/svcname`) only forward a LoadBalancer Service's ports to its pods: they are drawn as plain containers, and the Service's pods (Traefik, for k3s's own) publish those ports. Home Assistant on the host network with port 8123 is then the Home Assistant app the scan finds on its node, carrying the pod; Traefik is the app on the nodes' ports 80 and 443.

### Apps: Ingresses and IngressRoutes

Each host of an Ingress, and each `Host()` of a Traefik IngressRoute, is followed to the pods that serve it: **Ingress → Service → its EndpointSlices → pods** (without EndpointSlices, the Service's selector picks the pods). The hosts that lead to one Service are **one app** (a device `Kubernetes ingress` keyed `k8s:app:<namespace>/<service>`), hung **under the pods that serve it** (the ready ones first), with:

- `container`: its host names (`jellyfin.home.lan, watch.example.net`), the image of the container that listens on the target port (Omini names and draws the app after it: `jellyfin/jellyfin` is Jellyfin), the namespace, `running` or `not ready`, the pods behind it and how many are ready (`1/1 replicas`), and one port: **443 with TLS, else 80**, to the pod's target port (`443/tcp → 8096`).
- A service per URL (`https://jellyfin.home.lan/`, `http://api.home.lan/v2`), with the Ingress or IngressRoute it comes from, running while a pod is ready.

A URL is `https` when the host is under the Ingress's `spec.tls` (an entry without hosts covers them all) or Traefik's annotations ask for TLS (`traefik.ingress.kubernetes.io/router.tls: "true"`, or the `websecure` entry point); for an IngressRoute, when it has a `tls` section or uses the `websecure` entry point. An Ingress rule without a host is named after its load balancer's address.

Traefik rules are parsed for `Host(...)` and `HostHeader(...)`: ``Host(`a`) || Host(`b`)``, Traefik v2's ``Host(`a`, `b`)`` and rules combined with paths (``Host(`a`) && PathPrefix(`/api`)``) give each host; `!Host(...)`, `HostRegexp(...)` and `HostSNI(...)` name no single host and are skipped. The same IngressRoute in both API groups is read once.

Left out: a Service of type `ExternalName`, a backend that is a resource rather than a Service, a TraefikService (the dashboard's `api@internal`), a wildcard host, a Service with no pods, and a Service whose pods already publish ports on their node (they are already that app).

### What Omini shows

| On the map | From |
|---|---|
| The node's machine (from the scan, Proxmox...) with its OS, CPUs, memory and the kubelet's state in its panel | A node |
| A container under it per pod, with the pod's namespace, image and state; folded into a bubble above the fold threshold | A pod |
| An app under a pod, with its icon (by its image) and its host names in the **Container** section; offline while no pod behind it is ready | An Ingress or IngressRoute |
| The app the scan found on the node's port, carrying the pod | A pod with a hostPort, on the host network, or behind a LoadBalancer |

The app of an Ingress has **no "Open" button yet**: Omini makes web links from what its network scan finds on an address and port, and the Ingress's host (`https://grafana.home.lan`) is neither. Its URLs are in the integration's data and listed as the app's host names.

## Install

**Integrations → Add → Kubernetes** (when it is in Omini's plugin catalog), or install it from its address, `https://github.com/riccardoalv/omini-plugin-kubernetes`.

## A read-only ServiceAccount

Save this as `omini-rbac.yaml`. It creates an `omini` namespace with a ServiceAccount, a ClusterRole that can only `get` and `list` what the plugin reads (cluster-wide, since nodes have no namespace), its binding, and a Secret holding a long-lived token for that account:

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: omini
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: omini
  namespace: omini
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: omini-read
rules:
  - apiGroups: [""]
    resources: [nodes, pods, services]
    verbs: [get, list]
  - apiGroups: [discovery.k8s.io]
    resources: [endpointslices]
    verbs: [get, list]
  - apiGroups: [networking.k8s.io]
    resources: [ingresses]
    verbs: [get, list]
  # Traefik's IngressRoutes (k3s ships Traefik); harmless without its CRDs.
  - apiGroups: [traefik.io, traefik.containo.us]
    resources: [ingressroutes]
    verbs: [get, list]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: omini-read
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: omini-read
subjects:
  - kind: ServiceAccount
    name: omini
    namespace: omini
---
# A long-lived token for the ServiceAccount (Kubernetes 1.24+ no longer
# creates one by itself); Kubernetes fills it in.
apiVersion: v1
kind: Secret
metadata:
  name: omini
  namespace: omini
  annotations:
    kubernetes.io/service-account.name: omini
type: kubernetes.io/service-account-token
```

Apply it, then read the token (on k3s, `sudo k3s kubectl` works where `kubectl` is not set up):

```bash
kubectl apply -f omini-rbac.yaml
kubectl -n omini get secret omini -o jsonpath='{.data.token}' | base64 -d
```

Paste the token in **ServiceAccount token**. Check what it may do, if you like:

```bash
kubectl auth can-i --list --as=system:serviceaccount:omini:omini
```

No `endpoints` permission is needed: the plugin reads EndpointSlices, which replace them. Nothing in the role reads Secrets, ConfigMaps, logs or `exec`. To revoke the token, delete the Secret (`kubectl -n omini delete secret omini`) and apply the file again for a new one; `kubectl delete -f omini-rbac.yaml` removes everything.

**TLS.** k3s and kubeadm sign the API server's certificate with the cluster's own CA, so it is not checked by default (**Verify the TLS certificate** off). To check it, paste the cluster CA in **Cluster CA certificate** (Advanced): the same Secret holds it, already base64-encoded as the field accepts it:

```bash
kubectl -n omini get secret omini -o jsonpath='{.data.ca\.crt}'
```

(or the `certificate-authority-data` of a kubeconfig, or the PEM file itself, `/var/lib/rancher/k3s/server/tls/server-ca.crt` on a k3s server). The address must then be one the certificate names: k3s's names its node addresses, `127.0.0.1`, `kubernetes` and the `--tls-san` you gave it.

## Form fields

| Field | Example | Notes |
|---|---|---|
| API server address | `https://192.168.1.52:6443` | Without a scheme, `https://`; without a port, 6443. On k3s, any server node (or a load balancer in front of them) |
| ServiceAccount token | `eyJhbGciOi…` | Stored encrypted by Omini, sent only as `Authorization: Bearer`, never logged. One copied from the Secret without `base64 -d` is decoded |
| Show system pods | on | Off: the `kube-system` namespace's pods (and the apps they serve) are left out |
| Verify the TLS certificate (Advanced) | off | On: the system's trusted CAs check the API's certificate |
| Cluster CA certificate (Advanced) | `LS0tLS1CRUdJTi…` | PEM (its line breaks may be lost when pasted) or base64 of it. Given, the certificate is always checked against it |
| Timeout, seconds (Advanced) | `15` | How long to wait for each answer (5 to 120). A refused connection or a busy API (429, 503) is asked again, twice, with a pause; a read that timed out, once |

## How it works

Every request is a `GET` with the header `Authorization: Bearer <token>`. Lists are read cluster-wide, 500 objects at a time (`limit` and `continue`), so a large cluster is read in pages. A list the token may not read (403) or the cluster does not have (404) is skipped and logged, never failing the collection, except the nodes; **Test connection** lists each refused one with the permission it needs (`list ingresses.networking.k8s.io (the omini ClusterRole in the README)`). A rejected token (401) fails the run with a message that says so; the token is checked to hold only the characters a token can, so a pasted line break is refused before it reaches a request (and the message never repeats it).

| Endpoint | Read for |
|---|---|
| [`/version`](https://kubernetes.io/docs/reference/using-api/health-checks/) | The connection test: checks it is a Kubernetes API, and its version |
| [`/api/v1/nodes`](https://kubernetes.io/docs/reference/kubernetes-api/cluster-resources/node-v1/) | `metadata.name`, `metadata.labels` (`node-role.kubernetes.io/*`), `spec.unschedulable`, `status.addresses` (`InternalIP`, `ExternalIP`), `status.capacity` (`cpu`, `memory`), `status.conditions` (`Ready`, pressures), `status.nodeInfo` (`osImage`, `kubeletVersion`, `containerRuntimeVersion`, `kernelVersion`) |
| [`/api/v1/pods`](https://kubernetes.io/docs/reference/kubernetes-api/workload-resources/pod-v1/) | `metadata` (`name`, `namespace`, `labels`, `ownerReferences`, `deletionTimestamp`), `spec` (`nodeName`, `hostNetwork`, `containers[]`: `name`, `image`, `ports[]`), `status` (`phase`, `reason`, `podIP`, `conditions`, `containerStatuses[]`: `ready`, `restartCount`, `state`, `lastState`) |
| [`/api/v1/services`](https://kubernetes.io/docs/reference/kubernetes-api/service-resources/service-v1/) | `spec` (`type`, `selector`, `ports[]`: `name`, `port`, `targetPort`, `protocol`), `status.loadBalancer.ingress[].ip` |
| [`/apis/discovery.k8s.io/v1/endpointslices`](https://kubernetes.io/docs/reference/kubernetes-api/service-resources/endpoint-slice-v1/) | The label `kubernetes.io/service-name`, `ports[]` (`name`, `port`), `endpoints[].targetRef` (a pod) |
| [`/apis/networking.k8s.io/v1/ingresses`](https://kubernetes.io/docs/reference/kubernetes-api/service-resources/ingress-v1/) | `spec.rules[]` (`host`, `http.paths[]`: `path`, `backend.service`), `spec.defaultBackend`, `spec.tls[].hosts`, Traefik's `router.tls` and `router.entrypoints` annotations, `status.loadBalancer` |
| [`/apis/traefik.io/v1alpha1/ingressroutes`](https://doc.traefik.io/traefik/reference/routing-configuration/kubernetes/crd/http/ingressroute/), `/apis/traefik.containo.us/v1alpha1/ingressroutes` | `spec.entryPoints`, `spec.routes[]` (`match`, `kind`, `services[]`: `name`, `namespace`, `port`, `kind`), `spec.tls` |

IPv6 is first-class: a node's IPv6 InternalIP is among its addresses (a dual-stack node is reported at its IPv4 one), in its short form.

## Known limitations

- **No "Open" button on Ingress apps** yet (see [What Omini shows](#what-omini-shows)): Omini's model has no field for an app's URL that a plugin can give. Its host names are shown in the app's Container section.
- **Several Ingresses to one Service are one app**, and two Services served by the same pods on the same port (443 or 80) show one of them: Omini draws one app per machine (here, the pod) and port.
- **No MAC address for nodes**: Kubernetes has none. A node is merged by its InternalIP; one whose InternalIP is not on a network Omini sees stays a node of its own, with its pods below it.
- **No live CPU or memory use** of nodes or pods: that is the metrics server's API (`metrics.k8s.io`), not read in this first version. Uptimes are not reported either (the API has the node's creation time, not its boot time).
- **NodePort Services** are not shown as ports on the nodes (a LoadBalancer's are); nor are `IngressRouteTCP`/`IngressRouteUDP`, Gateway API routes (`HTTPRoute`) or other ingress controllers' own resources (an `Ingress` of any class is read).
- **Init and sidecar containers** are not listed; the pod's image is its first container's.
- **Managed clusters** (EKS, GKE, AKS) authenticate with their cloud's plugins in a kubeconfig; a ServiceAccount token works there too, but they were not tried.
- **Client certificates** and kubeconfig files are not supported: only a bearer token.

### Not verified on a live cluster

- The fixtures are shaped like a k3s v1.31 cluster's answers (three nodes, Traefik, ServiceLB, CoreDNS, local-path), built from the API reference and k3s's defaults, not recorded from a live cluster.
- That k3s's ServiceLB pods carry the label `svccontroller.k3s.cattle.io/svcname` on every version.
- How Omini places a node reported both by this plugin and by Proxmox (a k3s node in an LXC container or a VM): both are merged by address, which should give one node.

## Development

The plugin uses [uv](https://docs.astral.sh/uv/) and expects the Omini repository next to it (the SDK is in `../omini/sdk/python`):

```bash
uv run pytest          # tests, against k3s-shaped answers (tests/fixtures)
uv run ruff check .    # lint
uv run ruff format .   # format
```

Run it from a local Omini without installing it: `OMINI_PLUGIN_DIRS=../omini-plugin-kubernetes make run` in the Omini repository; every collection uses the current code.

## License

MIT
