from dt_shell import DTCommandAbs, DTShell

from .._workflow import run_workflow


class DTCommand(DTCommandAbs):
    help = "Check the machine learning runtime on the selected device"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        run_workflow("smoke", DTCommand.help, args)
