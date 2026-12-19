"""Reconcile an already confirmed external refund. This never moves money."""
import argparse

from . import clock, db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", help="payment:<id> or booking:<id> for missing payment IDs")
    parser.add_argument("--confirmed", required=True, action="store_true",
                        help="Confirm the external refund has completed")
    args = parser.parse_args()
    if not db.resolve_refund(args.reference, clock.now()):
        parser.exit(1, "No open incident matched this reference.\n")
    print("Incident resolved. The next scrape will reflect the updated balance.")


if __name__ == "__main__":
    main()
