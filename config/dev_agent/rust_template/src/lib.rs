//! The logic of the program. Keep it here, so that the tests can call it.

/// The text of `--help`.
pub const USAGE: &str = "usage: program [--help] [NAME]";

/// Run the program on its arguments, without the program name.
///
/// Returns the text to print, or the text of the error.
pub fn run(args: &[String]) -> Result<String, String> {
    match args {
        [] => Ok(greeting("world")),
        [flag] if flag == "--help" || flag == "-h" => Ok(USAGE.to_string()),
        [name] => Ok(greeting(name)),
        _ => Err(USAGE.to_string()),
    }
}

fn greeting(name: &str) -> String {
    format!("hello, {name}")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(words: &[&str]) -> Vec<String> {
        words.iter().map(|word| word.to_string()).collect()
    }

    #[test]
    fn a_name_is_greeted() {
        assert_eq!(run(&args(&["Ada"])), Ok("hello, Ada".to_string()));
    }

    #[test]
    fn help_prints_the_usage() {
        assert_eq!(run(&args(&["--help"])), Ok(USAGE.to_string()));
    }

    #[test]
    fn two_names_are_refused() {
        assert_eq!(run(&args(&["a", "b"])), Err(USAGE.to_string()));
    }
}
