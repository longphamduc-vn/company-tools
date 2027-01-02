"""Smart rule suggestion engine when dragging 1 or N emails onto a folder node."""

from __future__ import annotations

import re
from collections import Counter

from .models import ConditionAtom, MailMessage, RuleEntry, SuggestedRuleOption
from .rule_engine import evaluate_rule_entry
from .yaml_store import make_rule_id, parse_rule_entry

PUBLIC_DOMAINS = {
    "@gmail.com",
    "@outlook.com",
    "@hotmail.com",
    "@live.com",
    "@yahoo.com",
    "@icloud.com",
    "@proton.me",
    "@protonmail.com",
}


def _strip_reply_prefixes(subject: str) -> str:
    return re.sub(r"^\s*((re|fw|fwd|tr)\s*:\s*)+", "", subject or "", flags=re.IGNORECASE).strip()


def _extract_bracket_tags(subject: str) -> list[str]:
    clean = _strip_reply_prefixes(subject)
    return [m.group(0) for m in re.finditer(r"\[[^\[\]]{2,30}\]", clean)]


def _extract_domain(email_addr: str) -> str:
    addr = (email_addr or "").strip().lower()
    return ("@" + addr.rsplit("@", 1)[1]) if "@" in addr else ""


def _slug_sender_folder(mail: MailMessage) -> str:
    if mail.sender_name and "@" not in mail.sender_name:
        clean = re.sub(r"[\\/:*?\"<>|]+", "_", mail.sender_name).strip(" ._")
        if clean:
            return clean[:40]
    if mail.sender_email and "@" in mail.sender_email:
        return mail.sender_email.split("@", 1)[0][:40]
    return "sender"


def _count_matches(entries: list[RuleEntry], corpus: list[MailMessage], me_email: str = "") -> int:
    if not corpus:
        return 0
    return sum(1 for m in corpus if any(evaluate_rule_entry(e, m, {}, me_email) for e in entries))


def suggest_rules_for_mails(
    dropped_mails: list[MailMessage],
    corpus: list[MailMessage],
    target_folder_path: str,
    me_email: str = "",
) -> list[SuggestedRuleOption]:
    """Generate ranked rule suggestions for 1 or N emails dropped onto a folder."""
    if not dropped_mails:
        return []

    options: list[SuggestedRuleOption] = []
    senders = []
    seen_senders: set[str] = set()
    for m in dropped_mails:
        addr = (m.sender_email or "").strip().lower()
        if addr and addr not in seen_senders:
            senders.append((addr, m.sender_name or addr))
            seen_senders.add(addr)

    domains = sorted({_extract_domain(addr) for addr, _ in senders if _extract_domain(addr)})

    # 1. Single email dropped
    if len(dropped_mails) == 1:
        mail = dropped_mails[0]
        addr = (mail.sender_email or "").strip().lower()
        domain = _extract_domain(addr)

        if addr:
            r_sender = parse_rule_entry(addr)
            options.append(
                SuggestedRuleOption(
                    key="exact_sender",
                    title=f"Match sender: {addr}",
                    subtitle=f"Add '{addr}' into _rule of '{target_folder_path}' (most compact)",
                    kind="add_rule",
                    recommended=True,
                    match_count=_count_matches([r_sender], corpus, me_email),
                    rules=[r_sender],
                )
            )

        if domain:
            r_domain = parse_rule_entry(domain)
            warning = (
                f"Warning: '{domain}' is a public email domain and may match unintended emails!"
                if domain in PUBLIC_DOMAINS
                else None
            )
            options.append(
                SuggestedRuleOption(
                    key="sender_domain",
                    title=f"Match entire domain: {domain}",
                    subtitle=f"All senders from '{domain}' will route to '{target_folder_path}'",
                    kind="add_rule",
                    recommended=False,
                    warning=warning,
                    match_count=_count_matches([r_domain], corpus, me_email),
                    rules=[r_domain],
                )
            )

        tags = _extract_bracket_tags(mail.subject)
        if tags:
            tag = tags[0]
            r_tag = RuleEntry(
                id=make_rule_id(f"subj:{tag.lower()}"),
                label=f"Subject contains {tag}",
                all=[ConditionAtom(field="subject", op="contains", value=tag)],
            )
            options.append(
                SuggestedRuleOption(
                    key="subject_tag",
                    title=f"Match subject tag: {tag}",
                    subtitle=f"Matches any email whose subject contains '{tag}'",
                    kind="add_rule",
                    match_count=_count_matches([r_tag], corpus, me_email),
                    rules=[r_tag],
                )
            )
            if addr:
                r_combo = RuleEntry(
                    id=make_rule_id(f"combo:{addr}:{tag.lower()}"),
                    label=f"{addr} + {tag}",
                    all=[
                        ConditionAtom(field="from", op="equals", value=addr),
                        ConditionAtom(field="subject", op="contains", value=tag),
                    ],
                )
                options.append(
                    SuggestedRuleOption(
                        key="sender_and_tag",
                        title=f"Combined: {addr} AND {tag}",
                        subtitle="Matches only when both sender and subject tag match",
                        kind="add_rule",
                        match_count=_count_matches([r_combo], corpus, me_email),
                        rules=[r_combo],
                    )
                )

        # Distribution list / group recipient suggestion
        me_low = me_email.strip().lower()
        group_recips = [r.strip().lower() for r in [*mail.to, *mail.cc] if r.strip().lower() and r.strip().lower() != me_low]
        if group_recips:
            recip = group_recips[0]
            r_recip = RuleEntry(
                id=make_rule_id(f"to_cc:{recip}"),
                label=f"Recipient group: {recip}",
                all=[ConditionAtom(field="to_cc", op="contains", value=recip)],
            )
            options.append(
                SuggestedRuleOption(
                    key="recipient_group",
                    title=f"Match recipient (To/CC): {recip}",
                    subtitle="Ideal for mailing lists or shared team groups",
                    kind="add_rule",
                    match_count=_count_matches([r_recip], corpus, me_email),
                    rules=[r_recip],
                )
            )

        # Mode 2: Create subfolder per sender
        if addr:
            sub_name = _slug_sender_folder(mail)
            r_sub = parse_rule_entry(addr)
            options.append(
                SuggestedRuleOption(
                    key="create_subfolder_sender",
                    title=f"Create subfolder '{sub_name}' for this sender",
                    subtitle=f"Creates '{target_folder_path}/{sub_name}' and attaches '{addr}'",
                    kind="create_subfolder",
                    subfolder_name=sub_name,
                    match_count=_count_matches([r_sub], corpus, me_email),
                    rules=[r_sub],
                )
            )
        return options

    # 2. Multiple emails dropped at once -> Find common patterns + Distinct Sender List
    if len(senders) == 1:
        addr = senders[0][0]
        r_one = parse_rule_entry(addr)
        options.append(
            SuggestedRuleOption(
                key="common_sender",
                title=f"Common sender: {addr}",
                subtitle=f"All {len(dropped_mails)} emails are from '{addr}'",
                kind="add_rule",
                recommended=True,
                match_count=_count_matches([r_one], corpus, me_email),
                rules=[r_one],
            )
        )
    elif senders:
        sender_rules = [parse_rule_entry(addr) for addr, _ in senders]
        options.append(
            SuggestedRuleOption(
                key="distinct_senders",
                title=f"Add all {len(senders)} senders to _rule of '{target_folder_path}'",
                subtitle=", ".join(addr for addr, _ in senders[:4]) + ("..." if len(senders) > 4 else ""),
                kind="add_rule",
                recommended=True,
                match_count=_count_matches(sender_rules, corpus, me_email),
                rules=sender_rules,
            )
        )

    if len(domains) == 1:
        domain = domains[0]
        r_dom = parse_rule_entry(domain)
        warning = (
            f"Warning: '{domain}' is a public domain — filtering the whole domain is not recommended!"
            if domain in PUBLIC_DOMAINS
            else None
        )
        options.append(
            SuggestedRuleOption(
                key="common_domain",
                title=f"Common domain: {domain}",
                subtitle=f"Group all {len(dropped_mails)} emails into one rule for '{domain}'",
                kind="add_rule",
                recommended=len(senders) > 1 and warning is None,
                warning=warning,
                match_count=_count_matches([r_dom], corpus, me_email),
                rules=[r_dom],
            )
        )

    # Check common bracket tag across all dropped emails
    tag_counter: Counter[str] = Counter()
    for m in dropped_mails:
        for t in set(_extract_bracket_tags(m.subject)):
            tag_counter[t] += 1
    common_tags = [tag for tag, cnt in tag_counter.most_common() if cnt == len(dropped_mails)]
    if common_tags:
        tag = common_tags[0]
        r_tag = RuleEntry(
            id=make_rule_id(f"subj:{tag.lower()}"),
            label=f"Subject contains {tag}",
            all=[ConditionAtom(field="subject", op="contains", value=tag)],
        )
        options.append(
            SuggestedRuleOption(
                key="common_subject_tag",
                title=f"Common subject tag: {tag}",
                subtitle=f"All {len(dropped_mails)} emails contain '{tag}' in their subject",
                kind="add_rule",
                match_count=_count_matches([r_tag], corpus, me_email),
                rules=[r_tag],
            )
        )

    return options
