#!/usr/bin/env python3
"""Failed-job fallback. Normal runs start at HMC System > Load run."""
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import jobs

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--failed-job', required=True)
    args = parser.parse_args()
    try:
        jid = jobs.recovery(args.failed_job, 'loadrun')
        print('/_hmc/admin/tasks/loadrun (job '+jid+')')
    except Exception:
        raise SystemExit('Fallback failed; inspect the operation in HMC.')
