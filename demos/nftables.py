"""Show the nftables ruleset of each node: the tables, the base chains with their hooks, and the rules
with the most packets. The demo changes nothing.

    python demos/nftables.py
"""

import logging

import ktest_api

log = logging.getLogger("nftables")

TOP_RULES = 5  # the rules with the most packets to show for each node


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            # nftables() runs the exact command `nft -j list ruleset` under sudo: nft needs root to read.
            ruleset = node.netns.nftables()
            log.info(
                "%s: %d tables, %d chains, %d rules",
                node.name,
                *map(len, (ruleset.tables, ruleset.chains, ruleset.rules)),
            )
            for chain in ruleset.chains:
                if chain.hook:  # a base chain: the kernel sends packets to it
                    log.info(
                        "  %s %s %s: hook %s, priority %s, policy %s, %d rules",
                        chain.family,
                        chain.table,
                        chain.name,
                        chain.hook,
                        chain.priority,
                        chain.policy,
                        chain.rule_count,
                    )
            # A rule with no counter has packets None.
            busiest = sorted(ruleset.rules, key=lambda r: r.packets or 0, reverse=True)[:TOP_RULES]
            for rule in busiest:
                log.info("  %s packets: %s %s: %s", rule.packets, rule.table, rule.chain, rule.expr)


if __name__ == "__main__":
    main()
