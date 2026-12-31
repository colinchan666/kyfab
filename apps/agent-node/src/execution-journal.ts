/**
 * H-01 rev 2 node-side durable records for worker execution.
 *
 * - `claimExecution(runId, leaseId, permitId)` atomically records the
 *   single execution intent for a (run_id, lease_id) BEFORE the driver is
 *   invoked. A second claim (same or different permit) returns false, so
 *   the driver is never invoked twice for the same lease. If the journal
 *   is unavailable (throw), the caller must refuse to execute.
 * - `recordConfirmationPending` persists the actual-start confirmation
 *   before it is sent on the wire; `markConfirmationSent` clears it after
 *   a send. Pending confirmations survive a disconnect/restart and can be
 *   re-reported with the same permit id (the control plane accepts a late
 *   valid confirmation as evidence, never as a new start permit).
 *
 * The file-backed implementation keeps one JSON document and writes it
 * atomically (temp file + rename). Corrupt or unreadable storage throws,
 * which fails closed at the caller.
 */

import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

export interface PendingConfirmation {
  runId: string;
  leaseId: string;
  permitId: string;
}

export interface ExecutionJournal {
  /** True only for the first claim of (runId, leaseId). Throws if unavailable. */
  claimExecution(runId: string, leaseId: string, permitId: string): boolean;
  recordConfirmationPending(runId: string, leaseId: string, permitId: string): void;
  markConfirmationSent(runId: string, leaseId: string): void;
  listPendingConfirmations(): PendingConfirmation[];
}

interface StoredExecution {
  run_id: string;
  lease_id: string;
  permit_id: string;
}

interface StoredConfirmation {
  runId: string;
  leaseId: string;
  permitId: string;
}

interface JournalState {
  executions: StoredExecution[];
  pending_confirmations: StoredConfirmation[];
}

function emptyState(): JournalState {
  return { executions: [], pending_confirmations: [] };
}

/** In-memory journal for unit tests (same contract, no filesystem). */
export class MemoryExecutionJournal implements ExecutionJournal {
  private state: JournalState = emptyState();

  claimExecution(runId: string, leaseId: string, permitId: string): boolean {
    if (this.state.executions.some((e) => e.run_id === runId && e.lease_id === leaseId)) {
      return false;
    }
    this.state.executions.push({ run_id: runId, lease_id: leaseId, permit_id: permitId });
    return true;
  }

  recordConfirmationPending(runId: string, leaseId: string, permitId: string): void {
    if (this.state.pending_confirmations.some((p) => p.runId === runId && p.leaseId === leaseId)) {
      return;
    }
    this.state.pending_confirmations.push({ runId, leaseId, permitId });
  }

  markConfirmationSent(runId: string, leaseId: string): void {
    this.state.pending_confirmations = this.state.pending_confirmations.filter(
      (p) => !(p.runId === runId && p.leaseId === leaseId),
    );
  }

  listPendingConfirmations(): PendingConfirmation[] {
    return this.state.pending_confirmations.map((p) => ({ ...p }));
  }
}

/** File-backed journal: synchronous atomic persistence, fails closed. */
export class FileExecutionJournal implements ExecutionJournal {
  private readonly filePath: string;

  constructor(filePath: string) {
    this.filePath = filePath;
  }

  private load(): JournalState {
    let raw: string;
    try {
      raw = readFileSync(this.filePath, "utf8");
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      if (code === "ENOENT") return emptyState();
      throw error;
    }
    const parsed = JSON.parse(raw) as Partial<JournalState>;
    return {
      executions: Array.isArray(parsed.executions) ? parsed.executions : [],
      pending_confirmations: Array.isArray(parsed.pending_confirmations)
        ? parsed.pending_confirmations
        : [],
    };
  }

  private save(state: JournalState): void {
    mkdirSync(dirname(this.filePath), { recursive: true });
    const tmp = `${this.filePath}.${process.pid}.tmp`;
    writeFileSync(tmp, JSON.stringify(state), { encoding: "utf8", mode: 0o600 });
    renameSync(tmp, this.filePath);
  }

  claimExecution(runId: string, leaseId: string, permitId: string): boolean {
    const state = this.load();
    if (state.executions.some((e) => e.run_id === runId && e.lease_id === leaseId)) {
      return false;
    }
    state.executions.push({ run_id: runId, lease_id: leaseId, permit_id: permitId });
    this.save(state);
    return true;
  }

  recordConfirmationPending(runId: string, leaseId: string, permitId: string): void {
    const state = this.load();
    if (state.pending_confirmations.some((p) => p.runId === runId && p.leaseId === leaseId)) {
      return;
    }
    state.pending_confirmations.push({ runId, leaseId, permitId });
    this.save(state);
  }

  markConfirmationSent(runId: string, leaseId: string): void {
    const state = this.load();
    state.pending_confirmations = state.pending_confirmations.filter(
      (p) => !(p.runId === runId && p.leaseId === leaseId),
    );
    this.save(state);
  }

  listPendingConfirmations(): PendingConfirmation[] {
    return this.load().pending_confirmations.map((p) => ({ ...p }));
  }
}
