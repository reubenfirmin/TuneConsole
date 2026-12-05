#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Read agent work and record independent acceptance on GitHub.

Only reubenfirmin's issues and comments in TuneConsole are eligible. All recorded
editors must also be trusted. Incomplete edit histories are withheld; the user
can create a fresh, reviewed ticket instead. This is a content admission filter,
not a replacement for the agent's sandbox or instruction hierarchy.

Do not use shell redirection. Invoke the whitelisted ./scripts/agent-tickets.py
directly and use --output PATH to save the filtered JSON to a file.

    ./scripts/agent-tickets.py list --status Ready
    ./scripts/agent-tickets.py read 704
    ./scripts/agent-tickets.py read 704 --output /tmp/ticket-704.json
    ./scripts/agent-tickets.py verify 704 --record /tmp/review-704.md
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

OWNER = "reubenfirmin"
REPOSITORY = "TuneConsole"
PROJECT_ID = "PVT_kwHOANjzCc4BbZBg"
TRUSTED_AUTHORS = frozenset({OWNER})
STATUSES = ("Backlog", "Ready", "In progress", "In review", "Verified", "Reviewed", "Done")
STATUS_FIELD_ID = "PVTSSF_lAHOANjzCc4BbZBgzhWJ2q0"
VERIFIED_OPTION_ID = "b0e33012"
REVIEW_FIELDS = ("Requirements", "Outcome evidence", "Change inventory", "Test changes",
                 "End-to-end observation", "Rendered UI", "Cross-feature effects",
                 "Remaining gaps")

PROVENANCE = """
    author { __typename login }
    editor { __typename login }
    lastEditedAt
    userContentEdits(first:100) {
      nodes { editor { __typename login } }
      pageInfo { hasNextPage }
    }
"""
TITLE_PROVENANCE = """
    titleEdits:timelineItems(first:100, itemTypes:[RENAMED_TITLE_EVENT]) {
      nodes { ... on RenamedTitleEvent { actor { __typename login } } }
      pageInfo { hasNextPage }
    }
"""
LIST_QUERY = """
query($project:ID!, $cursor:String) {
  node(id:$project) {
    ... on ProjectV2 {
      id owner { ... on User { login } }
      items(first:100, after:$cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isArchived
          status:fieldValueByName(name:"Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          priority:fieldValueByName(name:"Priority") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          content {
            __typename
            ... on Issue {
              id number title state repository { nameWithOwner }
""" + PROVENANCE + TITLE_PROVENANCE + """
            }
          }
        }
      }
    }
  }
}
"""
READ_QUERY = """
query($owner:String!, $repo:String!, $number:Int!, $cursor:String) {
  repository(owner:$owner, name:$repo) {
    issue(number:$number) {
      __typename id number title body updatedAt repository { nameWithOwner }
""" + PROVENANCE + TITLE_PROVENANCE + """
      comments(first:100, after:$cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          body url isMinimized
""" + PROVENANCE + """
        }
      }
    }
  }
}
"""
VERIFY_ITEM_QUERY = """
query($owner:String!, $repo:String!, $number:Int!) {
  repository(owner:$owner, name:$repo) {
    issue(number:$number) {
      __typename id number updatedAt repository { nameWithOwner }
""" + PROVENANCE + TITLE_PROVENANCE + """
      projectItems(first:100) {
        pageInfo { hasNextPage }
        nodes {
          id isArchived project { id }
          status:fieldValueByName(name:"Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
        }
      }
    }
  }
}
"""
ADD_COMMENT = """
mutation($subject:ID!, $body:String!) {
  addComment(input:{subjectId:$subject, body:$body}) {
    commentEdge { node { url } }
  }
}
"""
VERIFY_STATUS = """
mutation($project:ID!, $item:ID!, $field:ID!, $option:String!) {
  updateProjectV2ItemFieldValue(input:{projectId:$project, itemId:$item,
    fieldId:$field, value:{singleSelectOptionId:$option}}) {
    projectV2Item {
      fieldValueByName(name:"Status") {
        ... on ProjectV2ItemFieldSingleSelectValue { name }
      }
    }
  }
}
"""


class TicketError(Exception):
    """A request cannot safely return ticket content."""


def api(query, **variables):
    try:
        result = subprocess.run(
            ["gh", "api", "--hostname", "github.com", "graphql", "--input", "-"],
            input=json.dumps({"query": query, "variables": variables}),
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode:
            raise TicketError("GitHub API request failed; no ticket content returned.")
        response = json.loads(result.stdout)
        if not isinstance(response, dict) or response.get("errors") or not isinstance(response.get("data"), dict):
            raise TicketError("Incomplete GitHub response; no ticket content returned.")
        return response["data"]
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise TicketError("Could not read GitHub; no ticket content returned.") from exc


def trusted_actor(actor):
    return (isinstance(actor, dict) and actor.get("__typename") == "User"
            and isinstance(actor.get("login"), str)
            and actor["login"].casefold() in TRUSTED_AUTHORS)


def trusted_edits(history, actor_field):
    if not isinstance(history, dict) or not isinstance(history.get("nodes"), list):
        return False
    info = history.get("pageInfo")
    return (isinstance(info, dict) and info.get("hasNextPage") is False
            and all(isinstance(edit, dict) and trusted_actor(edit.get(actor_field))
                    for edit in history["nodes"]))


def trusted_content(content):
    if not isinstance(content, dict) or not trusted_actor(content.get("author")):
        return False
    if "editor" not in content or "lastEditedAt" not in content:
        return False
    editor = content["editor"]
    if editor is not None and not trusted_actor(editor):
        return False
    history = content.get("userContentEdits")
    if not trusted_edits(history, "editor"):
        return False
    if content["lastEditedAt"] is not None and (not trusted_actor(editor) or not history["nodes"]):
        return False
    return True


def eligible_issue(issue):
    return (isinstance(issue, dict) and issue.get("__typename") == "Issue"
            and isinstance(issue.get("repository"), dict)
            and issue["repository"].get("nameWithOwner") == f"{OWNER}/{REPOSITORY}"
            and type(issue.get("number")) is int and issue["number"] > 0
            and trusted_content(issue) and trusted_edits(issue.get("titleEdits"), "actor"))


def connection_page(connection, seen):
    if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
        raise TicketError("Incomplete pagination; no ticket content returned.")
    info = connection.get("pageInfo")
    if not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool:
        raise TicketError("Incomplete pagination; no ticket content returned.")
    cursor = info.get("endCursor") if info["hasNextPage"] else None
    if info["hasNextPage"]:
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise TicketError("Invalid pagination cursor; no ticket content returned.")
        seen.add(cursor)
    return connection["nodes"], cursor


def issue_summary(issue):
    if not isinstance(issue.get("title"), str):
        raise TicketError("Incomplete ticket; no ticket content returned.")
    return {"number": issue["number"], "title": issue["title"],
            "url": f"https://github.com/{OWNER}/{REPOSITORY}/issues/{issue['number']}"}


def list_tickets(statuses):
    tickets, seen, cursor, withheld = [], set(), None, 0
    while True:
        project = api(LIST_QUERY, project=PROJECT_ID, cursor=cursor).get("node")
        if (not isinstance(project, dict) or project.get("id") != PROJECT_ID
                or not isinstance(project.get("owner"), dict)
                or project["owner"].get("login") != OWNER):
            raise TicketError("Unexpected project; no ticket content returned.")
        items, cursor = connection_page(project.get("items"), seen)
        for item in items:
            if not isinstance(item, dict):
                raise TicketError("Incomplete project item; no ticket content returned.")
            status = (item.get("status") or {}).get("name")
            if item.get("isArchived") is not False or status not in statuses:
                continue
            issue = item.get("content")
            if not eligible_issue(issue):
                withheld += 1
                continue
            tickets.append({**issue_summary(issue), "item_id": item["id"],
                            "status": status, "priority": (item.get("priority") or {}).get("name")})
        if cursor is None:
            return {"tickets": tickets, "withheld_items": withheld}


def read_ticket(number):
    seen, cursor, snapshot, comments, withheld = set(), None, None, [], 0
    while True:
        data = api(READ_QUERY, owner=OWNER, repo=REPOSITORY, number=number, cursor=cursor)
        issue = (data.get("repository") or {}).get("issue")
        if not eligible_issue(issue) or issue["number"] != number:
            raise TicketError("Ticket is missing or its authorship/edit history is not trusted.")
        if not isinstance(issue.get("body"), str) or not isinstance(issue.get("updatedAt"), str):
            raise TicketError("Incomplete ticket; no ticket content returned.")
        current = {**issue_summary(issue), "body": issue["body"], "updated_at": issue["updatedAt"]}
        if snapshot is not None and current != snapshot:
            raise TicketError("Ticket changed during reading; retry for a fresh snapshot.")
        snapshot = current
        page, cursor = connection_page(issue.get("comments"), seen)
        for comment in page:
            if (not trusted_content(comment) or comment.get("isMinimized") is not False):
                withheld += 1
                continue
            if not isinstance(comment.get("body"), str) or not isinstance(comment.get("url"), str):
                raise TicketError("Incomplete comment; no ticket content returned.")
            comments.append({"body": comment["body"], "url": comment["url"]})
        if cursor is None:
            return {**snapshot, "comments": comments, "withheld_comments": withheld}


def validate_review_record(body):
    if not isinstance(body, str) or not body.startswith("Review acceptance record\n"):
        raise TicketError("Review record must start with 'Review acceptance record'.")
    if re.search(r"^\s*- \[ \]", body, re.MULTILINE):
        raise TicketError("Review record has an unchecked item.")
    for field in REVIEW_FIELDS:
        pattern = rf"^- \[x\] \*\*{re.escape(field)}:\*\* (.+)$"
        answers = re.findall(pattern, body, re.MULTILINE)
        if len(answers) != 1 or not answers[0].strip():
            raise TicketError(f"Review record needs one checked {field} answer.")
        if field != "Remaining gaps" and len(answers[0].strip()) < 20:
            raise TicketError(f"Review record {field} answer needs concrete evidence.")
    outcome = body.split("- [x] **Outcome evidence:** ", 1)[1].split("\n- [x] **Change inventory:** ", 1)[0]
    rows = [line.strip() for line in outcome.splitlines() if line.strip().startswith("|")]
    if len(rows) < 3 or rows[0] != "| Required result | Independent observation | Scope and limits |":
        raise TicketError("Review record needs an outcome evidence table.")
    if rows[1] != "| --- | --- | --- |" or not all(
            len(cells := [cell.strip() for cell in row.strip("|").split("|")]) == 3
            and all(cell and cell != "..." for cell in cells)
            for row in rows[2:]):
        raise TicketError("Review record outcome evidence rows are incomplete.")
    gaps = re.findall(r"^- \[x\] \*\*Remaining gaps:\*\* (.+)$", body, re.MULTILINE)[0]
    if gaps.strip() != "None":
        raise TicketError("Keep the ticket In review while acceptance gaps remain.")


def verify_ticket(number, record):
    validate_review_record(record)
    ticket = read_ticket(number)
    issue = (api(VERIFY_ITEM_QUERY, owner=OWNER, repo=REPOSITORY,
                 number=number).get("repository") or {}).get("issue")
    if (not eligible_issue(issue) or issue["number"] != number
            or issue.get("updatedAt") != ticket["updated_at"]):
        raise TicketError("Ticket changed or is no longer trusted; no acceptance was recorded.")
    project_items = issue.get("projectItems")
    if (not isinstance(project_items, dict)
            or not isinstance(project_items.get("nodes"), list)
            or not isinstance(project_items.get("pageInfo"), dict)
            or project_items["pageInfo"].get("hasNextPage") is not False):
        raise TicketError("Incomplete project membership; no acceptance was recorded.")
    matches = [item for item in project_items["nodes"]
               if (isinstance(item, dict) and item.get("isArchived") is False
                   and isinstance(item.get("project"), dict)
                   and item["project"].get("id") == PROJECT_ID
                   and isinstance(item.get("status"), dict)
                   and item["status"].get("name") == "In review")]
    if len(matches) != 1 or not isinstance(matches[0].get("id"), str):
        raise TicketError("Ticket is not uniquely In review; no acceptance was recorded.")
    posted = api(ADD_COMMENT, subject=issue["id"], body=record)
    comment = ((posted.get("addComment") or {}).get("commentEdge") or {}).get("node") or {}
    if not isinstance(comment.get("url"), str) or not comment["url"]:
        raise TicketError("Review comment was not confirmed; status remains In review.")
    changed = api(VERIFY_STATUS, project=PROJECT_ID, item=matches[0]["id"],
                  field=STATUS_FIELD_ID, option=VERIFIED_OPTION_ID)
    status = ((changed.get("updateProjectV2ItemFieldValue") or {}).get("projectV2Item")
              or {}).get("fieldValueByName") or {}
    if status.get("name") != "Verified":
        raise TicketError("Verified board status was not confirmed.")
    return {"number": number, "status": "Verified", "review_comment": comment["url"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="List eligible issues by project status")
    listing.add_argument("--status", action="append", choices=STATUSES)
    reading = commands.add_parser("read", help="Read an eligible issue and filtered comments")
    reading.add_argument("number", type=int)
    verifying = commands.add_parser("verify", help="Post the required review record and move to Verified")
    verifying.add_argument("number", type=int)
    verifying.add_argument("--record", type=Path, required=True, metavar="PATH")
    for command in (listing, reading):
        command.add_argument("--output", type=Path, metavar="PATH",
                             help="Save filtered JSON to PATH; use this instead of shell redirection")
    args = parser.parse_args(argv)
    try:
        if args.command in ("read", "verify") and args.number < 1:
            raise TicketError("Ticket number must be positive.")
        if args.command == "list":
            result = list_tickets(args.status or ["Ready"])
        elif args.command == "read":
            result = read_ticket(args.number)
        else:
            try:
                record = args.record.read_text(encoding="utf-8")
            except OSError as exc:
                raise TicketError("Could not read review record; status remains In review.") from exc
            result = verify_ticket(args.number, record)
    except TicketError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    rendered = json.dumps(result, ensure_ascii=True, indent=2) + "\n"
    if args.command == "verify" or args.output is None:
        print(rendered, end="")
    else:
        try:
            args.output.write_text(rendered, encoding="utf-8")
        except OSError:
            print("Could not write ticket output.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
