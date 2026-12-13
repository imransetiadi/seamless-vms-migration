import { describe, expect, it } from 'vitest';
import { checkPort, EGRESS_OPEN_TCP_PORTS, portsOutsideEgress, timedOut } from './verificationEgress';

describe("the verification ports the control plane's egress opens (SDD §17, lab finding #20)", () => {
  it('opens the proposed verification ports and the API port, nothing else', () => {
    expect(EGRESS_OPEN_TCP_PORTS).toEqual([22, 443, 3389]);
  });

  it('lists each port outside them once, in order, and ignores what is not a port', () => {
    expect(portsOutsideEgress([22, 8080, 443, 5985, 8080, 0, 70000, Number.NaN, 3389])).toEqual([5985, 8080]);
    expect(portsOutsideEgress([22, 3389])).toEqual([]);
  });

  it("reads a check's port from its name", () => {
    expect(checkPort('tcp:8080')).toBe(8080);
    expect(checkPort('app:https:443')).toBe(443);
    expect(checkPort('app:tcp:5432')).toBe(5432);
    expect(checkPort('server_active')).toBeNull();
    expect(checkPort('console')).toBeNull();
  });

  it('tells a timeout from a refusal', () => {
    expect(timedOut('10.20.0.5:8080 unreachable (TimeoutError)')).toBe(true);
    expect(timedOut('10.20.0.5:8080 unreachable (ConnectTimeout)')).toBe(true);
    expect(timedOut('10.20.0.5:8080 unreachable (ConnectionRefusedError)')).toBe(false);
    expect(timedOut('connected to 10.20.0.5:8080 in 3 ms')).toBe(false);
  });
});
