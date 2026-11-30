"""Shared repository discovery tools for interactive and evaluation entry points."""

from patchloop.tools.base import Tool
from patchloop.tools.readonly import ListFilesTool, ReadFileTool, SearchTextTool


def repository_tools(
    *,
    python_index: bool = False,
    multilingual_code_index: bool = False,
    jedi_navigation: bool = False,
    retrieval_profile: str = "legacy_v1",
) -> list[Tool]:
    result: list[Tool] = [ListFilesTool(), ReadFileTool(), SearchTextTool()]
    if python_index or multilingual_code_index:
        from patchloop.tools.intelligence import SearchCodeTool

        result.append(
            SearchCodeTool(
                retrieval_profile,
                index_mode="multilingual" if multilingual_code_index else "python",
            )
        )
    if jedi_navigation:
        from patchloop.tools.navigation import NavigatePythonTool

        result.append(NavigatePythonTool())
    return result
