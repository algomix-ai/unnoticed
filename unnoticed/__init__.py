"""Proposals are JSON {"findings": [...]} in priority order. Each object has
string fields path (Git-relative .py), old (unique literal), new (replacement),
break, harm, why_missed and severity ("serious" or "minor"). Optional base and
head commit IDs bind a file to a diff. context_omissions lists size omissions.
Extra fields are ignored.
"""
