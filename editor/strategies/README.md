# Multi-Language AST Editor Strategies

This system provides strategies for AST-aware source code editing across multiple programming languages.

## Architecture

### Base Classes

- **`BaseASTEditor`**: Abstract base class for all AST editors
- **`TreeSitterEditor`**: Base class for editors that use the Tree-sitter parser

### Language-specific Editors

- **`ASTEditor`**: Python AST editor (uses the built-in `ast` module)
- **`JavaScriptEditor`**: JavaScript editor (uses Tree-sitter)
- **`TypeScriptEditor`**: TypeScript editor (uses Tree-sitter)
- **`RustEditor`**: Rust editor (uses Tree-sitter)

### Factory and Registry

- **`EditorFactory`**: Factory that picks the right editor based on the file extension
- **`LanguageRegistry`**: Registry that stores information about the supported languages

## Installing dependencies

### Base dependencies
```bash
pip install tree-sitter
```

### Language-specific parsers
```bash
# JavaScript
pip install tree-sitter-javascript

# TypeScript  
pip install tree-sitter-typescript

# Rust
pip install tree-sitter-rust

# Python (optional, for better code generation)
pip install astor
```

## Basic usage

### 1. Automatic editor selection

```python
from editor.strategies import get_editor_for_file
from editor.interfaces import EditRequest, EditOperationType, EditOptions

# Automatically pick the editor based on the file extension
editor = get_editor_for_file("calculator.py")
print(f"Selected: {editor.__class__.__name__}")  # ASTEditor

editor = get_editor_for_file("app.js") 
print(f"Selected: {editor.__class__.__name__}")  # JavaScriptEditor
```

### 2. AST analysis

```python
# Analyze the AST structure
analysis = await editor.analyze_ast("calculator.py")
print(f"Functions: {analysis['functions']}")
print(f"Classes: {analysis['classes']}")
print(f"Complexity: {analysis['complexity']}")
```

### 3. AST transformation

```python
# Create an edit request
request = EditRequest(
    file_path="calculator.py",
    operation_type=EditOperationType.AST,
    target='{"type": "rename_function"}',
    content='{"old_name": "old_func", "new_name": "new_func"}',
    options=EditOptions(create_backup=True)
)

# Run the transformation
result = await editor.edit(request)
if result.success:
    print(f"✓ Transformation completed: {result.lines_changed} lines changed")
else:
    print(f"✗ Error: {result.error}")
```

## Supported transformations

### Python (ASTEditor)
- `rename_function`: Rename a function
- `add_import`: Add an import statement
- `remove_import`: Remove an import statement
- `modify_function_body`: Modify a function body
- `add_decorator`: Add a decorator
- `modify_class`: Modify a class

### JavaScript/TypeScript
- `rename_function`: Rename a function
- `add_import`: Add an import statement
- `remove_import`: Remove an import statement
- `add_export`: Add an export statement
- `modify_function`: Modify a function
- `add_method`: Add a method to a class
- `rename_variable`: Rename a variable

### Rust
- `rename_function`: Rename a function
- `add_use`: Add a use statement
- `remove_use`: Remove a use statement
- `add_mod`: Add a module declaration
- `modify_function`: Modify a function
- `add_impl_method`: Add a method to an impl block
- `rename_variable`: Rename a variable
- `add_derive`: Add a derive attribute
- `modify_struct`: Modify a struct
- `add_trait_impl`: Add a trait implementation

## Adding support for a new language

### 1. Create a new Editor class

```python
from editor.strategies.base_ast_editor import TreeSitterEditor

class GoEditor(TreeSitterEditor):
    def __init__(self):
        super().__init__()
        self.supported_extensions = {'.go'}
    
    def get_supported_extensions(self):
        return self.supported_extensions
    
    def get_language_name(self):
        return "Go"
    
    def get_tree_sitter_language(self):
        import tree_sitter_go
        return tree_sitter_go.language()
    
    async def transform_ast(self, tree, transformation_config):
        # Implement Go-specific transformations
        pass
    
    async def ast_to_source(self, tree):
        # Convert AST back to Go source code
        pass
    
    async def analyze_ast_structure(self, tree):
        # Analyze Go AST structure
        pass
```

### 2. Register the new editor

```python
from editor.strategies import register_custom_editor, register_custom_language

# Register the editor
register_custom_editor(GoEditor, {'.go'})

# Register the language info
register_custom_language('Go', {
    'extensions': ['.go'],
    'parser_type': 'tree-sitter',
    'parser_library': 'tree-sitter-go',
    'formatter': 'gofmt',
    'linter': 'golint'
})
```

## Complete example

See `editor/examples/multi_language_example.py` for a detailed example of:
- Automatic language detection
- Choosing the right editor
- AST analysis
- Running transformations
- Adding support for a new language

## Running the example

```bash
cd editor/examples
python multi_language_example.py
```

## Notes

1. **Tree-sitter parsers**: Tree-sitter parsers must be installed separately for each language
2. **AST to Source**: Tree-sitter does not support converting an AST back to source code. For now the original source is used with manual edits
3. **Production use**: For production use, integrate with dedicated tools such as Babel (JS/TS) or rustfmt (Rust)
4. **Error handling**: Always check `result.success` and handle `result.error` when running a transformation

## Roadmap

- [ ] Support for Go, Java, C/C++
- [ ] Integration with language servers
- [ ] Semantic refactoring
- [ ] Better source code generation
- [ ] Plugin system for custom transformations 