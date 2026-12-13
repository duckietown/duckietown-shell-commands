from dt_shell import DTCommandAbs, DTShell

from utils.duckiematrix_unity_utils import run_unity_development


class DTCommand(DTCommandAbs):
    help = "Compile Duckiematrix and run its Unity Edit Mode tests."

    @staticmethod
    def command(shell: DTShell, args: list[str], **kwargs) -> None:
        run_unity_development("check", args)
