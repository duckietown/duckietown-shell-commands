from dt_shell import DTCommandAbs, DTShell

from .._viewer import view


class DTCommand(DTCommandAbs):
    help = "Open a saved decision, benchmark report, or Gym or Realtime recording"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        view(args)
