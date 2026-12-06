from pathlib import Path


def register(sub):
    actions = sub.add_parser("dream").add_subparsers(dest="action", required=True)
    for name in ("list", "plan", "run", "status", "rollback"):
        p = actions.add_parser(name)
        p.add_argument("--config", type=Path, required=True)
        p.add_argument("--state-dir", type=Path)
        p.add_argument("--json", action="store_true")
        if name in ("plan", "run", "rollback"):
            p.add_argument("job_id")
        elif name == "status":
            p.add_argument("job_id", nargs="?")
        if name == "run":
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--force", action="store_true")
        elif name == "rollback":
            p.add_argument("--run-id")
        p.set_defaults(handler=_command)


def _command(args):
    from .engine import DreamEngine
    from .schema import DreamConfig

    engine = DreamEngine(
        DreamConfig.load(args.config),
        args.state_dir or args.config.parent / ".dream-state",
    )
    if args.action == "list":
        return engine.list_jobs()
    if args.action == "run":
        return engine.run(args.job_id, dry_run=args.dry_run, force=args.force)
    if args.action == "rollback":
        return engine.rollback(args.job_id, args.run_id)
    return getattr(engine, args.action)(args.job_id)
