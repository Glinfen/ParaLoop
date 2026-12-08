"""Shared repository discovery tools for interactive and evaluation entry points."""

from paraloop.tools.base import Tool
from paraloop.tools.readonly import ListFilesTool, ReadFileTool, SearchTextTool


def repository_tools(
    *,
    python_index: bool = False,
    multilingual_code_index: bool = False,
    jedi_navigation: bool = False,
    retrieval_profile: str = "legacy_v1",
) -> list[Tool]:
    result: list[Tool] = [ListFilesTool(), ReadFileTool(), SearchTextTool()]
    if python_index or multilingual_code_index:
        from paraloop.tools.intelligence import SearchCodeTool

        result.append(
            SearchCodeTool(
                retrieval_profile,
                index_mode="multilingual" if multilingual_code_index else "python",
            )
        )
    if jedi_navigation:
        from paraloop.tools.navigation import NavigatePythonTool

        result.append(NavigatePythonTool())
    return result
