from dt_shell import DTCommandAbs, DTShell

from .._workflow import run_workflow


class DTCommand(DTCommandAbs):
    help = "Run an ML benchmark on one device or compare CPU with an accelerator"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        run_workflow("benchmark", DTCommand.help, args)
