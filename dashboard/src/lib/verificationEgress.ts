/**
 * The control plane's egress to the migrated VMs (SDD §17, lab finding #20): on Kubernetes and OpenShift the shipped
 * NetworkPolicy `seamless-allow-egress-external` opens TCP 22 and 3389 - the verification ports the plan form
 * proposes - and 443 for the cloud APIs, to any address. A verification check on another port gets no answer there
 * and times out, which fails the verification and, with `auto_rollback`, rolls the migration back: the port needs an
 * egress rule of its own.
 */
export const EGRESS_OPEN_TCP_PORTS: readonly number[] = [22, 443, 3389];

/** Each valid port the egress does not open, once, in order. */
export function portsOutsideEgress(ports: readonly number[]): number[] {
  const out = new Set<number>();
  for (const p of ports) {
    if (Number.isInteger(p) && p >= 1 && p <= 65535 && !EGRESS_OPEN_TCP_PORTS.includes(p)) out.add(p);
  }
  return [...out].sort((a, b) => a - b);
}

/** The port of a verification check - `tcp:<port>`, an application probe's `app:<kind>:<port>` - else null (SDD §7.5). */
export function checkPort(name: string): number | null {
  const m = /^(?:tcp|app:[a-z]+):(\d+)$/.exec(name);
  return m ? Number(m[1]) : null;
}

/** True when a check's detail says the probe got no answer in time: dropped on the way, never refused (SDD §7.5). */
export function timedOut(detail: string): boolean {
  return /\((?:TimeoutError|ConnectTimeout|ReadTimeout|timeout)\)\s*$/i.test(detail);
}

/** "22, 443 and 3389". */
export function listPorts(ports: readonly number[]): string {
  return ports.length <= 1 ? ports.join('') : `${ports.slice(0, -1).join(', ')} and ${ports.at(-1)}`;
}

/** Why a check on `port` got no answer, and the egress rule it needs when the policy does not open it. */
export function timeoutHint(port: number): string {
  const base = "No answer before the timeout: a security group or the guest's firewall drops the port, or the guest's service is not up.";
  if (EGRESS_OPEN_TCP_PORTS.includes(port)) return base;
  return `${base} On Kubernetes and OpenShift the control plane's NetworkPolicy opens TCP ${listPorts(EGRESS_OPEN_TCP_PORTS)} for these checks: TCP ${port} needs an egress rule of its own.`;
}
