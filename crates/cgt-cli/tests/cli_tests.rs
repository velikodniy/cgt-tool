use anyhow::{Context, Result};
use assert_cmd::Command;
use assert_cmd::cargo::cargo_bin_cmd;
use std::fs;
use std::path::{Path, PathBuf};
use tempfile::TempDir;

struct CliTest {
    _directory: TempDir,
    workdir: PathBuf,
    home: PathBuf,
}

impl CliTest {
    fn new() -> Result<Self> {
        let directory = tempfile::tempdir()?;
        let workdir = directory.path().join("work");
        let home = directory.path().join("home");
        fs::create_dir(&workdir)?;
        fs::create_dir(&home)?;
        Ok(Self {
            _directory: directory,
            workdir,
            home,
        })
    }

    fn command(&self) -> Command {
        let mut cmd = cargo_bin_cmd!("cgt-tool");
        cmd.current_dir(&self.workdir).env("HOME", &self.home);
        cmd
    }

    fn work_path(&self, name: &str) -> PathBuf {
        self.workdir.join(name)
    }
}

fn repo_path(path: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .join(path)
}

fn schwab_fixture(name: &str) -> PathBuf {
    repo_path("crates/cgt-converter/tests/fixtures/schwab").join(name)
}

#[test]
fn test_cli_parse_fails_without_args() -> Result<()> {
    CliTest::new()?.command().assert().failure();
    Ok(())
}

#[test]
fn test_cli_report_fails_without_file() -> Result<()> {
    CliTest::new()?.command().arg("report").assert().failure();
    Ok(())
}

#[test]
fn test_cli_parse_success() -> Result<()> {
    let test = CliTest::new()?;
    let mut cmd = test.command();
    cmd.arg("parse")
        .arg(repo_path("tests/inputs/Simple.cgt"))
        .assert()
        .success();
    Ok(())
}

/// Stems of every fixture in `tests/inputs`, sorted for deterministic ordering.
fn fixture_stems() -> Result<Vec<String>> {
    let mut stems = Vec::new();
    for entry in fs::read_dir(repo_path("tests/inputs"))? {
        let path = entry?.path();
        if path.extension().is_some_and(|ext| ext == "cgt") {
            let stem = path
                .file_stem()
                .and_then(|stem| stem.to_str())
                .with_context(|| format!("Invalid fixture name: {}", path.display()))?;
            stems.push(stem.to_owned());
        }
    }
    stems.sort();
    Ok(stems)
}

#[test]
fn test_plain_format_outputs() -> Result<()> {
    let test = CliTest::new()?;
    for name in fixture_stems()? {
        let input_path = repo_path(&format!("tests/inputs/{name}.cgt"));
        let expected_path = repo_path(&format!("tests/plain/{name}.txt"));

        let expected_output = fs::read_to_string(&expected_path)
            .with_context(|| format!("Failed to read {}", expected_path.display()))?;

        let mut cmd = test.command();
        let output = cmd
            .arg("report")
            .arg("--format")
            .arg("plain")
            .arg(&input_path)
            .output()
            .with_context(|| format!("Failed to run CLI for {name}"))?;

        assert!(
            output.status.success(),
            "CLI failed for {}: {}",
            name,
            String::from_utf8_lossy(&output.stderr)
        );

        let actual_output = String::from_utf8_lossy(&output.stdout);
        assert_eq!(
            actual_output, expected_output,
            "Output mismatch for {}",
            name
        );
    }
    Ok(())
}

#[test]
fn test_pdf_format_generates_valid_pdfs() -> Result<()> {
    let test = CliTest::new()?;
    for name in fixture_stems()? {
        let input_path = repo_path(&format!("tests/inputs/{name}.cgt"));
        let output_path = test.work_path(&format!("{name}.pdf"));

        let mut cmd = test.command();
        let output = cmd
            .arg("report")
            .arg("--format")
            .arg("pdf")
            .arg("--output")
            .arg(&output_path)
            .arg(&input_path)
            .output()
            .with_context(|| format!("Failed to run CLI for {name}"))?;

        assert!(
            output.status.success(),
            "CLI failed for {}: {}",
            name,
            String::from_utf8_lossy(&output.stderr)
        );

        let pdf_content =
            fs::read(&output_path).with_context(|| format!("Failed to read PDF for {name}"))?;
        assert!(
            pdf_content.starts_with(b"%PDF"),
            "Invalid PDF header for {}",
            name
        );
    }
    Ok(())
}

#[test]
fn test_convert_schwab_basic() -> Result<()> {
    let test = CliTest::new()?;
    let mut cmd = test.command();
    cmd.arg("convert")
        .arg("schwab")
        .arg(schwab_fixture("transactions_basic.json"))
        .assert()
        .success()
        .stdout(predicates::str::contains("2023-04-25 BUY XYZZ"))
        .stdout(predicates::str::contains("@ 125.50 USD"))
        .stdout(predicates::str::contains("2023-05-10 SELL XYZZ"))
        .stdout(predicates::str::contains("# Converted from Charles Schwab"));
    Ok(())
}

#[test]
fn test_convert_schwab_with_awards() -> Result<()> {
    let test = CliTest::new()?;
    let mut cmd = test.command();
    cmd.arg("convert")
        .arg("schwab")
        .arg(schwab_fixture("transactions_rsu.json"))
        .arg("--awards")
        .arg(schwab_fixture("awards.json"))
        .assert()
        .success()
        .stdout(predicates::str::contains("# RSU Vesting"))
        .stdout(predicates::str::contains(
            "2023-04-25 BUY XYZZ 67.2 @ 125.6445",
        ));
    Ok(())
}

#[test]
fn test_convert_schwab_rsu_without_awards_fails() -> Result<()> {
    let test = CliTest::new()?;
    let mut cmd = test.command();
    cmd.arg("convert")
        .arg("schwab")
        .arg(schwab_fixture("transactions_rsu.json"))
        .assert()
        .failure();
    Ok(())
}

#[test]
fn test_parse_multiple_files() -> Result<()> {
    let test = CliTest::new()?;
    let file1 = test.work_path("first.cgt");
    let file2 = test.work_path("second.cgt");

    fs::write(&file1, "2018-01-01 BUY AAPL 10 @ 100.00\n")?;
    fs::write(&file2, "2018-01-02 BUY AAPL 5 @ 110.00\n")?;

    let output = test
        .command()
        .arg("parse")
        .arg(&file1)
        .arg(&file2)
        .output()?;

    assert!(output.status.success(), "CLI should succeed");

    let stdout = String::from_utf8_lossy(&output.stdout);
    // Should contain both transactions
    assert!(stdout.contains("2018-01-01"), "Should contain first date");
    assert!(stdout.contains("2018-01-02"), "Should contain second date");
    Ok(())
}

#[test]
fn test_report_multiple_files() -> Result<()> {
    let test = CliTest::new()?;
    let file1 = test.work_path("buy.cgt");
    let file2 = test.work_path("sell.cgt");

    fs::write(&file1, "2018-08-01 BUY AAPL 10 @ 100.00\n")?;
    fs::write(&file2, "2018-08-02 SELL AAPL 10 @ 110.00\n")?;

    let mut cmd = test.command();
    let output = cmd
        .arg("report")
        .arg("--year")
        .arg("2018")
        .arg("--format")
        .arg("plain")
        .arg(&file1)
        .arg(&file2)
        .output()?;

    assert!(
        output.status.success(),
        "CLI should succeed: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let stdout = String::from_utf8_lossy(&output.stdout);
    // Should show a gain from the combined transactions
    assert!(stdout.contains("AAPL"), "Should contain ticker");
    assert!(stdout.contains("2018/19"), "Should show tax year");
    Ok(())
}

#[test]
fn test_pdf_multiple_files_default_filename() -> Result<()> {
    let test = CliTest::new()?;
    let file1 = test.work_path("buy.cgt");
    let file2 = test.work_path("sell.cgt");

    fs::write(&file1, "2018-08-01 BUY AAPL 10 @ 100.00\n")?;
    fs::write(&file2, "2018-08-02 SELL AAPL 10 @ 110.00\n")?;

    let mut cmd = test.command();
    let output = cmd
        .arg("report")
        .arg("--year")
        .arg("2018")
        .arg("--format")
        .arg("pdf")
        .arg(&file1)
        .arg(&file2)
        .output()?;

    assert!(
        output.status.success(),
        "CLI should succeed: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains("report.pdf"),
        "Should output to report.pdf for multiple files"
    );
    assert!(fs::read(test.work_path("report.pdf"))?.starts_with(b"%PDF"));
    Ok(())
}

#[test]
fn test_pdf_overwrite_protection() -> Result<()> {
    let test = CliTest::new()?;
    let input_file = test.work_path("input.cgt");
    let existing_pdf = test.work_path("input.pdf");

    fs::write(
        &input_file,
        "2018-08-01 BUY AAPL 10 @ 100.00\n2018-08-02 SELL AAPL 10 @ 110.00\n",
    )?;

    // Create an existing PDF file that should not be overwritten
    fs::write(&existing_pdf, "existing content")?;

    let mut cmd = test.command();
    let output = cmd
        .arg("report")
        .arg("--year")
        .arg("2018")
        .arg("--format")
        .arg("pdf")
        .arg(&input_file)
        .output()?;

    // Should fail because file exists
    assert!(
        !output.status.success(),
        "CLI should fail when output file exists"
    );

    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("already exists"),
        "Should mention file exists: {}",
        stderr
    );
    assert!(
        stderr.contains("--output"),
        "Should suggest using --output: {}",
        stderr
    );

    // Verify existing file was not modified
    let content = fs::read_to_string(&existing_pdf)?;
    assert_eq!(content, "existing content", "File should not be modified");

    test.command()
        .args(["report", "--year", "2018", "--format", "pdf", "--output"])
        .arg(&existing_pdf)
        .arg(&input_file)
        .assert()
        .success();
    assert!(fs::read(&existing_pdf)?.starts_with(b"%PDF-"));
    Ok(())
}

#[cfg(unix)]
#[test]
fn test_pdf_default_path_refuses_dangling_symlink() -> Result<()> {
    let test = CliTest::new()?;
    let input = test.work_path("input.cgt");
    let default_path = test.work_path("input.pdf");
    let missing_target = test.work_path("missing.pdf");
    fs::write(
        &input,
        "2018-08-01 BUY AAPL 10 @ 100.00\n2018-08-02 SELL AAPL 10 @ 110.00\n",
    )?;
    std::os::unix::fs::symlink(&missing_target, &default_path)?;

    test.command()
        .args(["report", "--year", "2018", "--format", "pdf"])
        .arg(&input)
        .assert()
        .failure()
        .stderr(predicates::str::contains(format!(
            "Output file '{}' already exists. Use --output to specify a different path.",
            default_path.display()
        )));
    assert_eq!(fs::read_link(&default_path)?, missing_target);
    assert!(!missing_target.try_exists()?);
    Ok(())
}

#[test]
fn web_example_generates_a_report() -> Result<(), Box<dyn std::error::Error>> {
    let output = cargo_bin_cmd!("cgt-tool")
        .env_remove("HOME")
        .args(["report", "--format", "json", "../../web/example.cgt"])
        .output()?;
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );

    let report: serde_json::Value = serde_json::from_slice(&output.stdout)?;
    let years = report["tax_years"].as_array().ok_or("Missing tax years")?;
    let disposals_by_year: Vec<_> = years
        .iter()
        .map(|year| (year["period"].as_str(), year["disposal_count"].as_u64()))
        .collect();
    assert_eq!(
        disposals_by_year,
        [(Some("2023/24"), Some(2)), (Some("2024/25"), Some(4))]
    );
    Ok(())
}
