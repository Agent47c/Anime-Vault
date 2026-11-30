"""Chrome native-host entry point: stdout contains framed JSON only."""
# AUDIT-START
import os
if os.environ.get('APP_PROFILE') == '1':
    from app.audit_profile import bootstrap
    bootstrap()
# AUDIT-END
from app.core.chrome_bridge import run

if __name__=='__main__':
    import sys
    from pathlib import Path
    args=sys.argv[1:]
    if getattr(sys,'frozen',False):
        if len(args)<3 or args[0]!='--desktop' or not Path(args[1]).is_absolute():
            raise SystemExit(2)
        raise SystemExit(run(args[2:],desktop_executable=args[1]))
    raise SystemExit(run(args))
