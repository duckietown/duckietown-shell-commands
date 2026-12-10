from dt_shell import DTCommandAbs, DTShell

from .._workflow import run_workflow


class DTCommand(DTCommandAbs):
    help = "Train an ML algorithm in Gym or Realtime mode in the Duckiematrix"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        run_workflow("train", DTCommand.help, args)
