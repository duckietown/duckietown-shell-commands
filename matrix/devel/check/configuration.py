import argparse

from dt_shell.commands import DTCommandConfigurationAbs

from utils.duckiematrix_unity_utils import unity_development_parser


class DTCommandConfiguration(DTCommandConfigurationAbs):
    @classmethod
    def parser(cls, *args, **kwargs) -> argparse.ArgumentParser:
        return unity_development_parser("check")
