"""autodl_safe — managed lifecycle CLI for AutoDL ordinary instances.

Architecture: Slurm-style job truth + Kubernetes-style lease heartbeat +
multi-signal idle reaper + AutoDL timed-shutdown as 72h platform failsafe.

Control boundary:
  * foreground CLI      — the ONLY component with START authority
  * local supervisor    — STOP + RENEW_FAILSAFE only (no START code path)
  * remote job wrapper  — process group / exit code / logs only
"""

__version__ = "0.1.0"