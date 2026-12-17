""" test_language.py — language detection, mode allow-lists, comment syntax. """
from src.language import (
    detect_language,
    is_allowed_for_mode,
    language_for_extension,
    line_comment_prefix,
    strip_comments_and_strings,
)


def test_language_for_extension_maps_all_supported_extensions():
    assert language_for_extension(".txt") == "text"
    assert language_for_extension(".pdf") == "text"
    assert language_for_extension(".docx") == "text"
    assert language_for_extension(".py") == "python"
    assert language_for_extension(".java") == "java"
    assert language_for_extension(".c") == "c"
    assert language_for_extension(".cpp") == "cpp"


def test_language_for_extension_unknown_returns_none():
    assert language_for_extension(".exe") is None


def test_is_allowed_for_mode_text_modes_reject_code():
    assert is_allowed_for_mode(".txt", "text_similarity") is True
    assert is_allowed_for_mode(".py", "text_similarity") is False


def test_is_allowed_for_mode_code_modes_reject_text():
    assert is_allowed_for_mode(".py", "code_similarity") is True
    assert is_allowed_for_mode(".java", "code_similarity") is True
    assert is_allowed_for_mode(".docx", "code_similarity") is False


def test_line_comment_prefix_python_vs_c_family():
    assert line_comment_prefix("python") == "#"
    assert line_comment_prefix("java") == "//"
    assert line_comment_prefix("c") == "//"
    assert line_comment_prefix("cpp") == "//"
    assert line_comment_prefix("text") is None


def test_strip_comments_and_strings_removes_line_comment():
    result = strip_comments_and_strings("int x = 1; // set x\nint y = 2;", "c")
    assert "set x" not in result
    assert "int y = 2" in result


def test_strip_comments_and_strings_removes_block_comment():
    result = strip_comments_and_strings("int x = 1; /* explanation */ int y = 2;", "java")
    assert "explanation" not in result
    assert "int y = 2" in result


def test_strip_comments_and_strings_removes_string_contents():
    result = strip_comments_and_strings('char *s = "// not a comment";', "c")
    assert "not a comment" not in result


def test_detect_language_python():
    code = "def add(a, b):\n    return a + b\n\nif __name__ == '__main__':\n    print(add(1, 2))\n"
    lang, confidence = detect_language(code)
    assert lang == "python"
    assert confidence > 0.5


def test_detect_language_java():
    code = (
        "public class Main {\n"
        "    public static void main(String[] args) {\n"
        "        System.out.println(new Main());\n"
        "    }\n"
        "}\n"
    )
    lang, confidence = detect_language(code)
    assert lang == "java"
    assert confidence > 0.5


def test_detect_language_c():
    code = "#include <stdio.h>\nint main() {\n    printf(\"hi\");\n    return 0;\n}\n"
    lang, confidence = detect_language(code)
    assert lang == "c"


def test_detect_language_cpp():
    code = (
        "#include <iostream>\n"
        "using namespace std;\n"
        "template<typename T>\n"
        "class Box { public: T value; };\n"
        "int main() { std::cout << \"hi\"; }\n"
    )
    lang, confidence = detect_language(code)
    assert lang == "cpp"


def test_detect_language_empty_returns_zero_confidence():
    lang, confidence = detect_language("   ")
    assert confidence == 0.0


def test_detect_language_ambiguous_returns_zero_confidence():
    """Plain English prose has none of the code signatures."""
    lang, confidence = detect_language("The weather today is quite pleasant and sunny.")
    assert confidence == 0.0


def test_apostrophe_in_a_comment_does_not_swallow_the_code():
    """A lone `'` inside `// it's` must not be read as the start of a char literal."""
    from src.language import blank_comments_and_strings

    code = "// it's a helper\nint add(int a, int b) { return a + b; }\nchar c = 'x';\n"
    stripped = strip_comments_and_strings(code, "c")
    assert "int add(int a, int b)" in stripped
    assert "return a + b" in stripped
    assert "it's" not in stripped
    blanked = blank_comments_and_strings(code, "c")
    assert len(blanked) == len(code)
    assert "int add(int a, int b)" in blanked


def test_comment_marker_inside_a_string_is_not_a_comment():
    code = 'printf("http://x.com"); int y = 2;\n'
    stripped = strip_comments_and_strings(code, "c")
    assert "int y = 2;" in stripped
    assert "x.com" not in stripped


def test_block_comment_spanning_lines_is_removed_but_offsets_survive_blanking():
    from src.language import blank_comments_and_strings

    code = "int a; /* it's\n multi */ int b;\n"
    assert "multi" not in strip_comments_and_strings(code, "java")
    blanked = blank_comments_and_strings(code, "java")
    assert len(blanked) == len(code)
    assert blanked.count("\n") == code.count("\n")
    assert "int b;" in blanked
