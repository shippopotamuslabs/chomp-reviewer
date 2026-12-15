//! Text-to-JSON tolerance for model session output (CHOMP-99).
//!
//! The lens and synthesis prompts demand a bare JSON envelope, but
//! the model sometimes wraps its answer anyway — a markdown code
//! fence, a line of prose before the object — and the strict
//! `serde_json::from_str` on the raw text then fails at line 1
//! column 1 even though the envelope itself is well-formed
//! (observed in production under v2.7.2: synthesis outages after
//! every producer completed). [`extract_json_payload`] recovers the
//! payload: it unwraps a code fence when one is present and then
//! extracts the first balanced JSON object. Nothing after extraction
//! changes: the envelope types still reject unknown keys and the
//! callers' validation runs exactly as before, so this loosens only
//! the text-to-JSON step, never the schema.
//!
//! [`failure_excerpt`] renders the bounded, redacted excerpt of a
//! raw model output that parse-failure records carry, so the next
//! failure of this kind is diagnosable from the decisions artifact
//! instead of guesswork.

/// Maximum characters of raw model output retained in a
/// parse-failure record.
const EXCERPT_CHARS: usize = 500;

/// Recover the JSON payload from a model's final text: unwrap a
/// markdown code fence when present, then return the first balanced
/// `{...}` object. When no balanced object exists, return the
/// (fence-stripped) text trimmed, so the caller's JSON parser
/// produces its usual error against the closest thing to the payload
/// there is.
pub(crate) fn extract_json_payload(text: &str) -> &str {
    let candidate = strip_code_fence(text.trim());
    match find_balanced_object(candidate) {
        Some(slice) => slice,
        None => candidate.trim(),
    }
}

/// Unwrap a markdown code fence: when the text contains a fence,
/// the payload is what sits between the opening fence's line and
/// the next fence (or the end of the text when the closing fence is
/// missing). Text without a fence passes through unchanged.
fn strip_code_fence(text: &str) -> &str {
    let Some(fence_start) = text.find("```") else {
        return text;
    };
    let after_fence = &text[fence_start + 3..];
    // The opening fence may carry a language tag (`json`); the
    // payload starts after that line.
    let body = match after_fence.find('\n') {
        Some(newline) => &after_fence[newline + 1..],
        None => return text,
    };
    match body.find("```") {
        Some(end) => &body[..end],
        None => body,
    }
}

/// Find the first balanced `{...}` object in `text`, tracking string
/// literals and escapes so braces inside strings do not count.
/// Returns the object's slice, or `None` when the text holds no
/// complete object.
fn find_balanced_object(text: &str) -> Option<&str> {
    let bytes = text.as_bytes();
    let start = bytes.iter().position(|byte| *byte == b'{')?;
    let mut depth = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    for (offset, byte) in bytes.iter().enumerate().skip(start) {
        if in_string {
            if escaped {
                escaped = false;
            } else if *byte == b'\\' {
                escaped = true;
            } else if *byte == b'"' {
                in_string = false;
            }
            continue;
        }
        match byte {
            b'"' => in_string = true,
            b'{' => depth += 1,
            b'}' => {
                depth -= 1;
                if depth == 0 {
                    return Some(&text[start..=offset]);
                }
            }
            _ => {}
        }
    }
    None
}

/// A bounded, redacted excerpt of raw model output for a
/// parse-failure record: at most [`EXCERPT_CHARS`] characters of the
/// redacted text, with the retained length stated so a truncated
/// excerpt never masquerades as the whole output.
pub(crate) fn failure_excerpt(text: &str) -> String {
    let redacted = chomp::tools::redact_text(text);
    let total = redacted.chars().count();
    if total <= EXCERPT_CHARS {
        return format!("raw output ({total} chars): {redacted}");
    }
    let head: String = redacted.chars().take(EXCERPT_CHARS).collect();
    format!("raw output (first {EXCERPT_CHARS} of {total} chars): {head}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bare_json_passes_through() {
        let text = "{\"findings\": []}";
        assert_eq!(extract_json_payload(text), text);
    }

    #[test]
    fn fenced_json_is_unwrapped() {
        let text = "```json\n{\"findings\": []}\n```";
        assert_eq!(extract_json_payload(text), "{\"findings\": []}");
    }

    #[test]
    fn untagged_and_unclosed_fences_are_unwrapped() {
        assert_eq!(
            extract_json_payload("```\n{\"findings\": []}\n```"),
            "{\"findings\": []}"
        );
        assert_eq!(
            extract_json_payload("```json\n{\"findings\": []}"),
            "{\"findings\": []}"
        );
    }

    #[test]
    fn preamble_before_the_object_is_skipped() {
        let text = "Here is the review you asked for:\n{\"findings\": []}";
        assert_eq!(extract_json_payload(text), "{\"findings\": []}");
    }

    #[test]
    fn preamble_before_a_fence_is_skipped() {
        let text = "The adjudication is complete.\n```json\n{\"findings\": []}\n```\n";
        assert_eq!(extract_json_payload(text), "{\"findings\": []}");
    }

    #[test]
    fn trailing_prose_after_the_object_is_dropped() {
        let text = "{\"findings\": []}\nThat is the whole review.";
        assert_eq!(extract_json_payload(text), "{\"findings\": []}");
    }

    #[test]
    fn braces_inside_strings_do_not_unbalance_the_scan() {
        let text = "preamble {\"note\": \"a } brace and a { one\", \"findings\": []} trailing";
        assert_eq!(
            extract_json_payload(text),
            "{\"note\": \"a } brace and a { one\", \"findings\": []}"
        );
    }

    #[test]
    fn garbage_yields_no_object_and_falls_back_to_the_text() {
        let text = "no json here at all";
        assert_eq!(extract_json_payload(text), text);
        // An unbalanced opening brace is not a complete object.
        assert_eq!(extract_json_payload("{\"findings\": ["), "{\"findings\": [");
    }

    #[test]
    fn excerpt_is_bounded_and_states_the_total() {
        let text = "x".repeat(2_000);
        let excerpt = failure_excerpt(&text);
        assert!(excerpt.contains("first 500 of 2000 chars"), "{excerpt}");
        assert!(excerpt.len() < 600, "{excerpt}");
    }

    #[test]
    fn excerpt_keeps_short_output_whole() {
        let excerpt = failure_excerpt("{\"findings\": [");
        assert!(excerpt.contains("raw output (14 chars)"), "{excerpt}");
        assert!(excerpt.contains("{\"findings\": ["), "{excerpt}");
    }
}
