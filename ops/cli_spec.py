"""Commands of the ops CLI — shared by ops.py (argparse, help) and the ai CLI (scripts/ai.py: overview,
help, tab completion). Plain data without imports: the ai CLI reads it on every TAB.

Texts are English and marked with N_() for translation; they are translated where they are shown
(scripts/i18n.py, catalog scripts/locale/de.json)."""


def N_(text: str) -> str:   # translation marker (same as i18n.N_, kept local: this module imports nothing)
    return text


NO_AI = ("--no-ai", N_("no AI summary in the report"))
QUIET = ("--quiet", N_("no macOS notification"))
DRY_RUN = ("--dry-run", N_("only show what would happen"))

# command → (one-line summary, details for "ops COMMAND --help", options)
COMMANDS = {
    "status": (N_("overview: schedules, last runs, latest report"),
               N_("Only shows, changes nothing. Also: ai ops without a command."), []),
    "report": (N_("report + what the agents did since you last looked"),
               N_("Examples:\n  ai ops report                       latest report\n"
                  "  ai ops report --changes             what changed when and why (30 days)\n"
                  "  ai ops report --changes --days 7    only the last 7 days"),
               [("--changes", N_("change history instead of the report")),
                ("--days", N_("period for --changes in days (default 30)"))]),
    "health": (N_("check state + available updates"),
               N_("Docker/Kubernetes, pods, storage, AI stack, secrets, repo, updates — read-only, changes nothing."),
               [NO_AI, QUIET, ("--no-updates", N_("skip the update check (faster)"))]),
    "patch": (N_("update everything, then a health check"),
              N_("Brew (incl. Docker Desktop), Open WebUI, ArgoCD, ingress-nginx, mlx-lm, MemPalace and — when\n"
                 "due — the gateway key rotation. Every step with rollback. Runs daily at 9:30 by itself."),
              [DRY_RUN, NO_AI, QUIET, ("--auto", N_("only run if today's scheduled run has not happened (launchd)"))]),
    "recovery": (N_("try out the newest backups with a copy"),
                 N_("Starts Open WebUI and MemPalace with copies of their newest backups, without touching the running system.\n"
                    "The daily run does this once a week by itself and backs up Open WebUI every day."),
                 [NO_AI, QUIET]),
    "scan": (N_("look for known vulnerabilities"),
             N_("Scans the images in the cluster and the AI programs with grype. Warns only about what is exploited or likely to be.\n"
                "The daily run does this once a week by itself. Accepted ones, with their reason: .grype.yaml"),
             [NO_AI, QUIET]),
    "approve": (N_("review and approve queued major updates"),
                N_("Minor/major versions where the scout found something relevant wait here for your y/n."),
                [("--yes", N_("apply all queued updates without asking")), DRY_RUN, NO_AI]),
    "versions": (N_("installed versions compared with the tested set"),
                 N_("The tested set is versions.json in the repo. Exit code 1 if something differs."),
                 [("--write", N_("record the installed versions as the tested set"))]),
    "rotate": (N_("replace the gateway key now, without downtime"),
               N_("Otherwise automatic every 90 days in the patch run. Run it right away if you suspect a leak.\n"
                  "Flow, failures, emergency: docs/runbooks/secret-rotation.md"),
               [("--dry-run", N_("only check whether a rotation would work now")), NO_AI, QUIET]),
    "admin-key": (N_("store the Open WebUI admin key from the clipboard"),
                  N_("Copy the key in Open WebUI with the copy icon, then: ai ops admin-key\n"
                     "It is checked (format, accepted by Open WebUI), stored in the keychain, the clipboard cleared.\n"
                     "An invalid value never replaces the current key."), []),
}

# overview of "ops --help", grouped by task
GROUPS = (
    (N_("Look"), ("status", "report")),
    (N_("Check and update"), ("health", "patch", "recovery", "scan", "approve", "versions")),
    (N_("Secrets"), ("rotate", "admin-key")),
)
