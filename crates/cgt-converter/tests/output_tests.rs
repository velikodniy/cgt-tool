//! Tests for cgt-converter output.rs (DSL line formatting)

use cgt_converter::output::format_comment;

#[test]
fn test_format_comment() {
    assert_eq!(format_comment("Test comment"), "# Test comment");
}
