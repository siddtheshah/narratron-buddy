package gamesdk

import (
	"fmt"
	"math"
)

// Schema represents a JSON Schema Draft 2020-12 object without $ref or regexes.
type Schema map[string]any

// IntOpt configures integer schema constraints.
type IntOpt func(Schema)

// Min sets the inclusive minimum on an integer schema.
func Min(v int) IntOpt {
	return func(s Schema) { s["minimum"] = v }
}

// Max sets the inclusive maximum on an integer schema.
func Max(v int) IntOpt {
	return func(s Schema) { s["maximum"] = v }
}

// IntEnum restricts an integer schema to a fixed set of allowed values.
func IntEnum(values ...int) IntOpt {
	return func(s Schema) {
		delete(s, "type")
		enum := make([]any, len(values))
		for i, v := range values {
			enum[i] = v
		}
		s["enum"] = enum
	}
}

// IntSchema constructs an integer JSON Schema.
func IntSchema(opts ...IntOpt) Schema {
	s := Schema{"type": "integer"}
	for _, opt := range opts {
		opt(s)
	}
	return s
}

// BoolSchema constructs a boolean JSON Schema.
func BoolSchema() Schema {
	return Schema{"type": "boolean"}
}

// StringOpt configures string schema constraints.
type StringOpt func(Schema)

// MinLen sets the minimum string length.
func MinLen(n int) StringOpt {
	return func(s Schema) { s["minLength"] = n }
}

// MaxLen sets the maximum string length.
func MaxLen(n int) StringOpt {
	return func(s Schema) { s["maxLength"] = n }
}

// StringEnum restricts a string schema to a fixed set of allowed values.
func StringEnum(values ...string) StringOpt {
	return func(s Schema) {
		delete(s, "type")
		enum := make([]any, len(values))
		for i, v := range values {
			enum[i] = v
		}
		s["enum"] = enum
	}
}

// StringSchema constructs a string JSON Schema.
func StringSchema(opts ...StringOpt) Schema {
	s := Schema{"type": "string"}
	for _, opt := range opts {
		opt(s)
	}
	return s
}

// ListOpt configures array schema constraints.
type ListOpt func(Schema)

// MinItems sets the minimum number of array elements.
func MinItems(n int) ListOpt {
	return func(s Schema) { s["minItems"] = n }
}

// MaxItems sets the maximum number of array elements.
func MaxItems(n int) ListOpt {
	return func(s Schema) { s["maxItems"] = n }
}

// FixedLen sets both minItems and maxItems to n.
func FixedLen(n int) ListOpt {
	return func(s Schema) {
		s["minItems"] = n
		s["maxItems"] = n
	}
}

// ArraySchema constructs an array JSON Schema.
func ArraySchema(itemSchema Schema, opts ...ListOpt) Schema {
	s := Schema{
		"type":  "array",
		"items": itemSchema,
	}
	for _, opt := range opts {
		opt(s)
	}
	return s
}

// ObjectSchema constructs a closed object JSON Schema where all properties are required by default.
func ObjectSchema(properties map[string]Schema, required ...string) Schema {
	props := make(map[string]any, len(properties))
	for k, v := range properties {
		props[k] = v
	}
	s := Schema{
		"type":                 "object",
		"properties":           props,
		"additionalProperties": false,
	}
	if len(required) > 0 {
		s["required"] = required
	}
	return s
}

// EmptyObjectSchema constructs a closed empty JSON object schema (for zero-argument actions).
func EmptyObjectSchema() Schema {
	return Schema{
		"type":                 "object",
		"additionalProperties": false,
	}
}

// EnumSchema constructs an enum JSON Schema from arbitrary JSON-compatible values.
func EnumSchema(values ...any) Schema {
	return Schema{"enum": values}
}

func validateSchemaNode(path string, node any) error {
	switch v := node.(type) {
	case bool:
		return nil
	case Schema:
		return validateSchemaMap(path, map[string]any(v))
	case map[string]any:
		return validateSchemaMap(path, v)
	default:
		return fmt.Errorf("%s: schema must be an object or boolean", path)
	}
}

func validateSchemaMap(path string, m map[string]any) error {
	for _, forbidden := range []string{"$ref", "$dynamicRef"} {
		if _, ok := m[forbidden]; ok {
			return fmt.Errorf("%s: game schemas cannot contain %q references", path, forbidden)
		}
	}
	for _, forbidden := range []string{"pattern", "patternProperties"} {
		if _, ok := m[forbidden]; ok {
			return fmt.Errorf("%s: game schemas cannot contain %q regular expressions", path, forbidden)
		}
	}
	for _, kw := range []string{"properties", "$defs", "definitions", "dependentSchemas"} {
		raw, ok := m[kw]
		if !ok {
			continue
		}
		children, ok := raw.(map[string]any)
		if !ok {
			if sc, ok2 := raw.(map[string]Schema); ok2 {
				for k, child := range sc {
					if err := validateSchemaNode(path+"."+kw+"."+k, child); err != nil {
						return err
					}
				}
				continue
			}
			return fmt.Errorf("%s.%s: must be a mapping", path, kw)
		}
		for k, child := range children {
			if err := validateSchemaNode(path+"."+kw+"."+k, child); err != nil {
				return err
			}
		}
	}
	for _, kw := range []string{"allOf", "anyOf", "oneOf", "prefixItems"} {
		raw, ok := m[kw]
		if !ok {
			continue
		}
		list, ok := raw.([]any)
		if !ok {
			return fmt.Errorf("%s.%s: must be a list", path, kw)
		}
		for i, child := range list {
			if err := validateSchemaNode(fmt.Sprintf("%s.%s[%d]", path, kw, i), child); err != nil {
				return err
			}
		}
	}
	for _, kw := range []string{
		"items", "contains", "not", "if", "then", "else",
		"additionalProperties", "unevaluatedProperties", "unevaluatedItems", "propertyNames",
	} {
		if child, ok := m[kw]; ok {
			if err := validateSchemaNode(path+"."+kw, child); err != nil {
				return err
			}
		}
	}
	return nil
}

func checkJSONValue(path string, v any) error {
	switch x := v.(type) {
	case nil, bool, string, int, int8, int16, int32, int64, uint, uint8, uint16, uint32, uint64:
		return nil
	case float32:
		if math.IsNaN(float64(x)) || math.IsInf(float64(x), 0) {
			return fmt.Errorf("%s: non-finite float is not allowed", path)
		}
		return nil
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			return fmt.Errorf("%s: non-finite float is not allowed", path)
		}
		return nil
	case []any:
		for i, item := range x {
			if err := checkJSONValue(fmt.Sprintf("%s[%d]", path, i), item); err != nil {
				return err
			}
		}
		return nil
	case []int:
		return nil
	case []string:
		return nil
	case []bool:
		return nil
	case map[string]any:
		for k, item := range x {
			if err := checkJSONValue(path+"."+k, item); err != nil {
				return err
			}
		}
		return nil
	default:
		return nil
	}
}
