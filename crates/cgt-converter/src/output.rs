/// Format a comment line
pub fn format_comment(text: &str) -> String {
    text.split(['\r', '\n'])
        .map(|line| format!("# {line}"))
        .collect::<Vec<_>>()
        .join("\n")
}

/// Generate header comments for a converted file
pub fn generate_header(broker: &str, source_files: &[String], skipped_count: usize) -> String {
    let mut lines = vec![
        format_comment(&format!("Converted from {} export", broker)),
        format_comment(&format!("Source files: {}", source_files.join(", "))),
    ];

    if skipped_count > 0 {
        lines.push(format_comment(&format!(
            "SKIPPED: {} transactions not CGT-relevant",
            skipped_count
        )));
    }

    lines.push(String::new()); // Blank line after header
    lines.join("\n")
}
