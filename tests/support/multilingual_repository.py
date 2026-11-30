"""Source files shared by the multilingual index and runtime tests."""

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from textwrap import dedent

import pytest

DEFINITIONS = {
    "pycalc.checkout.python_receipt_total": "pycalc/checkout.py",
    "calc.Calculator.Divide": "calc/divide.go",
    "example.Invoice.invoiceAmount": "java/src/main/java/example/Invoice.java",
    "web/checkout::javascriptSubtotal": "web/checkout.js",
    "web/fees::calculateFees": "web/fees.ts",
    "web/components/Badge::BadgeLabel": "web/components/Badge.jsx",
    "web/components/Receipt::ReceiptPanel": "web/components/Receipt.tsx",
}
TEST_PAIRS = {
    ("pycalc/checkout.py", "tests/test_checkout.py"),
    ("calc/divide.go", "calc/divide_test.go"),
    ("java/src/main/java/example/Invoice.java", "java/src/test/java/example/InvoiceTests.java"),
    ("web/checkout.js", "web/checkout.test.js"),
    ("web/fees.ts", "web/fees.spec.js"),
    ("web/components/Badge.jsx", "web/components/Badge.test.jsx"),
    ("web/components/Receipt.tsx", "web/components/Receipt.test.tsx"),
}

SOURCES = {
    "pycalc/checkout.py": """
        def python_receipt_total(subtotal, tax):
            return subtotal + tax
    """,
    "tests/test_checkout.py": """
        from pycalc.checkout import python_receipt_total

        def test_checkout():
            assert python_receipt_total(8, 2) == 10
    """,
    "calc/divide.go": """
        package calc

        type Calculator[T any] struct{}

        func (c *Calculator[T]) Divide(dividend, divisor int) int {
            return normalize(dividend) / divisor
        }
    """,
    "calc/normalize.go": """
        package calc

        func normalize(value int) int {
            return value
        }
    """,
    "calc/divide_test.go": """
        package calc_test

        import (
            "testing"
            "example.test/project/calc"
        )

        func TestDivide(t *testing.T) {
            var calculator calc.Calculator[int]
            if calculator.Divide(8, 2) != 4 {
                t.Fatal("unexpected quotient")
            }
        }
    """,
    "java/src/main/java/example/Invoice.java": """
        package example;

        public class Invoice {
            public Invoice() {}

            public int invoiceAmount(int subtotal, int tax) {
                return subtotal + tax;
            }

            int round(int v) { return refine(v); } int round(String v) { return size(v); }
            int refine(int value) { return value; }
            int size(String value) { return value.length(); }
        }
    """,
    "java/src/test/java/example/InvoiceTests.java": """
        package example;
        import example.Invoice;

        class InvoiceTests {
            void invoiceTest() {
                new Invoice().invoiceAmount(8, 2);
            }
        }
    """,
    "web/checkout.js": """
        export function javascriptSubtotal(items) {
            return items.length;
        }
    """,
    "web/checkout.test.js": """
        import { javascriptSubtotal } from "./checkout.js";
        javascriptSubtotal([1, 2, 3]);
    """,
    "web/fees.ts": """
        export interface Rate { value: number }
        export type Kind = "standard" | "discount";

        export const calculateFees = (subtotal: number): number => {
            return subtotal * 0.10;
        };
    """,
    "web/fees.spec.js": """
        import { calculateFees } from "./fees";
        calculateFees(50);
    """,
    "web/components/Badge.jsx": """
        export const BadgeLabel = ({ label }) => <span>{label}</span>;
    """,
    "web/components/Badge.test.jsx": """
        import { BadgeLabel } from "./Badge.jsx";
        export const demo = <BadgeLabel label="example" />;
    """,
    "web/components/Receipt.tsx": """
        export function ReceiptPanel({ amount }: { amount: number }) {
            return <strong>{amount}</strong>;
        }
    """,
    "web/components/Receipt.test.tsx": """
        import { ReceiptPanel } from "./Receipt";
        export const demo = <ReceiptPanel amount={42} />;
    """,
}


def write_mixed_repository(root: Path) -> None:
    for relative_path, source in SOURCES.items():
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(source).lstrip("\n"), encoding="utf-8", newline="\n")


def skip_without_code_index() -> None:
    try:
        version("tree-sitter")
    except PackageNotFoundError:
        pytest.skip("code-index extra is not installed")
