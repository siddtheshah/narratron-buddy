package gamesdk

import (
	"encoding/json"
	"fmt"
	"reflect"
	"strconv"
	"strings"
)

// SchemaFromStruct derives a Narratron-compliant JSON Schema (Draft 2020-12, no $ref,
// no regex, additionalProperties: false) from a Go struct value or reflect.Type.
//
// Supported `schema:"..."` struct tags (comma-separated):
//   - min=N, max=N          (int bounds)
//   - minLen=N, maxLen=N    (string bounds)
//   - enum=a|b|c            (int or string enum values)
//   - minItems=N, maxItems=N, fixedLen=N (slice length bounds)
//   - itemMin=N, itemMax=N, itemMinLen=N, itemMaxLen=N, itemEnum=a|b|c (slice item constraints)
//   - optional              (do not add field to required)
func SchemaFromStruct(sample any) (Schema, error) {
	t := reflect.TypeOf(sample)
	if t == nil {
		return nil, fmt.Errorf("SchemaFromStruct: sample cannot be nil")
	}
	if t.Kind() == reflect.Pointer {
		t = t.Elem()
	}
	if t.Kind() != reflect.Struct {
		return nil, fmt.Errorf("SchemaFromStruct: expected struct, got %s", t.Kind())
	}
	return schemaFromType(t, "", map[reflect.Type]bool{})
}

func jsonFieldName(f reflect.StructField) (string, bool) {
	tag := f.Tag.Get("json")
	if tag == "-" {
		return "", false
	}
	if tag == "" {
		return f.Name, true
	}
	name, _, _ := strings.Cut(tag, ",")
	if name == "" {
		return f.Name, true
	}
	return name, true
}

func jsonOmitempty(f reflect.StructField) bool {
	tag := f.Tag.Get("json")
	if tag == "" || tag == "-" {
		return false
	}
	_, rest, ok := strings.Cut(tag, ",")
	if !ok {
		return false
	}
	for _, opt := range strings.Split(rest, ",") {
		if strings.TrimSpace(opt) == "omitempty" {
			return true
		}
	}
	return false
}

func parseTagOptions(tag string) map[string]string {
	opts := map[string]string{}
	if strings.TrimSpace(tag) == "" {
		return opts
	}
	for _, part := range strings.Split(tag, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		k, v, hasEq := strings.Cut(part, "=")
		k = strings.TrimSpace(k)
		if hasEq {
			opts[k] = strings.TrimSpace(v)
		} else {
			opts[k] = "true"
		}
	}
	return opts
}

func schemaFromType(t reflect.Type, schemaTag string, visiting map[reflect.Type]bool) (Schema, error) {
	for t.Kind() == reflect.Pointer {
		t = t.Elem()
	}
	opts := parseTagOptions(schemaTag)

	switch t.Kind() {
	case reflect.Bool:
		return BoolSchema(), nil

	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64,
		reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		s := Schema{"type": "integer"}
		if err := applyIntConstraints(s, opts, ""); err != nil {
			return nil, err
		}
		return s, nil

	case reflect.Float32, reflect.Float64:
		s := Schema{"type": "number"}
		return s, nil

	case reflect.String:
		s := Schema{"type": "string"}
		if err := applyStringConstraints(s, opts, ""); err != nil {
			return nil, err
		}
		return s, nil

	case reflect.Slice, reflect.Array:
		elemTag := extractItemTag(opts)
		itemSchema, err := schemaFromType(t.Elem(), elemTag, visiting)
		if err != nil {
			return nil, err
		}
		s := Schema{
			"type":  "array",
			"items": itemSchema,
		}
		if t.Kind() == reflect.Array {
			s["minItems"] = t.Len()
			s["maxItems"] = t.Len()
		}
		if raw, ok := opts["fixedLen"]; ok {
			n, err := strconv.Atoi(raw)
			if err != nil {
				return nil, fmt.Errorf("invalid fixedLen=%q: %w", raw, err)
			}
			s["minItems"] = n
			s["maxItems"] = n
		}
		if raw, ok := opts["minItems"]; ok {
			n, err := strconv.Atoi(raw)
			if err != nil {
				return nil, fmt.Errorf("invalid minItems=%q: %w", raw, err)
			}
			s["minItems"] = n
		}
		if raw, ok := opts["maxItems"]; ok {
			n, err := strconv.Atoi(raw)
			if err != nil {
				return nil, fmt.Errorf("invalid maxItems=%q: %w", raw, err)
			}
			s["maxItems"] = n
		}
		return s, nil

	case reflect.Map:
		if t.Key().Kind() != reflect.String {
			return nil, fmt.Errorf("map key type must be string, got %s", t.Key())
		}
		valSchema, err := schemaFromType(t.Elem(), extractItemTag(opts), visiting)
		if err != nil {
			return nil, err
		}
		return Schema{
			"type":                 "object",
			"additionalProperties": valSchema,
		}, nil

	case reflect.Struct:
		if visiting[t] {
			return nil, fmt.Errorf("recursive struct type %s is not supported by Narratron JSON Schema", t.Name())
		}
		visiting[t] = true
		defer delete(visiting, t)

		props := make(map[string]any, t.NumField())
		required := make([]string, 0, t.NumField())
		for i := 0; i < t.NumField(); i++ {
			f := t.Field(i)
			if !f.IsExported() {
				continue
			}
			name, include := jsonFieldName(f)
			if !include {
				continue
			}
			fieldOpts := parseTagOptions(f.Tag.Get("schema"))
			fieldSchema, err := schemaFromType(f.Type, f.Tag.Get("schema"), visiting)
			if err != nil {
				return nil, fmt.Errorf("field %s.%s: %w", t.Name(), f.Name, err)
			}
			props[name] = fieldSchema
			if fieldOpts["optional"] != "true" {
				required = append(required, name)
			}
		}
		s := Schema{
			"type":                 "object",
			"properties":           props,
			"additionalProperties": false,
		}
		if len(required) > 0 {
			s["required"] = required
		}
		return s, nil

	default:
		return nil, fmt.Errorf("unsupported Go type %s for JSON Schema", t)
	}
}

func extractItemTag(opts map[string]string) string {
	var parts []string
	mapping := map[string]string{
		"itemMin":    "min",
		"itemMax":    "max",
		"itemMinLen": "minLen",
		"itemMaxLen": "maxLen",
		"itemEnum":   "enum",
	}
	for src, dst := range mapping {
		if val, ok := opts[src]; ok {
			parts = append(parts, dst+"="+val)
		}
	}
	return strings.Join(parts, ",")
}

func applyIntConstraints(s Schema, opts map[string]string, prefix string) error {
	if raw, ok := opts[prefix+"enum"]; ok {
		delete(s, "type")
		tokens := strings.Split(raw, "|")
		vals := make([]any, len(tokens))
		for i, tok := range tokens {
			n, err := strconv.Atoi(strings.TrimSpace(tok))
			if err != nil {
				return fmt.Errorf("invalid integer enum value %q: %w", tok, err)
			}
			vals[i] = n
		}
		s["enum"] = vals
		return nil
	}
	if raw, ok := opts[prefix+"min"]; ok {
		n, err := strconv.Atoi(raw)
		if err != nil {
			return fmt.Errorf("invalid min=%q: %w", raw, err)
		}
		s["minimum"] = n
	}
	if raw, ok := opts[prefix+"max"]; ok {
		n, err := strconv.Atoi(raw)
		if err != nil {
			return fmt.Errorf("invalid max=%q: %w", raw, err)
		}
		s["maximum"] = n
	}
	return nil
}

func applyStringConstraints(s Schema, opts map[string]string, prefix string) error {
	if raw, ok := opts[prefix+"enum"]; ok {
		delete(s, "type")
		tokens := strings.Split(raw, "|")
		vals := make([]any, len(tokens))
		for i, tok := range tokens {
			vals[i] = tok
		}
		s["enum"] = vals
		return nil
	}
	if raw, ok := opts[prefix+"minLen"]; ok {
		n, err := strconv.Atoi(raw)
		if err != nil {
			return fmt.Errorf("invalid minLen=%q: %w", raw, err)
		}
		s["minLength"] = n
	}
	if raw, ok := opts[prefix+"maxLen"]; ok {
		n, err := strconv.Atoi(raw)
		if err != nil {
			return fmt.Errorf("invalid maxLen=%q: %w", raw, err)
		}
		s["maxLength"] = n
	}
	return nil
}

// normalizeGoValue converts a Go struct/slice/map into JSON-compatible Go values,
// turning nil slices into empty []any{} and nil maps into empty map[string]any{}
// so that JSON Schema validation never fails on null for empty arrays/objects.
func normalizeGoValue(v reflect.Value) (any, error) {
	if !v.IsValid() {
		return nil, nil
	}
	for v.Kind() == reflect.Pointer || v.Kind() == reflect.Interface {
		if v.IsNil() {
			return nil, nil
		}
		v = v.Elem()
	}
	switch v.Kind() {
	case reflect.Bool:
		return v.Bool(), nil
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		return int(v.Int()), nil
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		return int(v.Uint()), nil
	case reflect.Float32, reflect.Float64:
		return v.Float(), nil
	case reflect.String:
		return v.String(), nil
	case reflect.Slice, reflect.Array:
		out := make([]any, v.Len())
		for i := 0; i < v.Len(); i++ {
			item, err := normalizeGoValue(v.Index(i))
			if err != nil {
				return nil, err
			}
			out[i] = item
		}
		return out, nil
	case reflect.Map:
		if v.Type().Key().Kind() != reflect.String {
			return nil, fmt.Errorf("map keys must be strings, got %s", v.Type().Key())
		}
		out := make(map[string]any, v.Len())
		iter := v.MapRange()
		for iter.Next() {
			val, err := normalizeGoValue(iter.Value())
			if err != nil {
				return nil, err
			}
			out[iter.Key().String()] = val
		}
		return out, nil
	case reflect.Struct:
		out := make(map[string]any, v.NumField())
		t := v.Type()
		for i := 0; i < t.NumField(); i++ {
			f := t.Field(i)
			if !f.IsExported() {
				continue
			}
			name, include := jsonFieldName(f)
			if !include {
				continue
			}
			fv := v.Field(i)
			if jsonOmitempty(f) && (fv.Kind() == reflect.Pointer || fv.Kind() == reflect.Interface) && fv.IsNil() {
				continue
			}
			val, err := normalizeGoValue(fv)
			if err != nil {
				return nil, err
			}
			out[name] = val
		}
		return out, nil
	default:
		// Fall back to JSON round-trip for custom types.
		raw, err := json.Marshal(v.Interface())
		if err != nil {
			return nil, err
		}
		var out any
		if err := json.Unmarshal(raw, &out); err != nil {
			return nil, err
		}
		return out, nil
	}
}

// collectNativeTypes walks a Go reflect.Type and returns all struct types reachable from it
// so they can be registered with cel-go's ext.NativeTypes.
func collectNativeTypes(t reflect.Type, out map[reflect.Type]bool) {
	if t == nil {
		return
	}
	for t.Kind() == reflect.Pointer {
		t = t.Elem()
	}
	switch t.Kind() {
	case reflect.Struct:
		if out[t] {
			return
		}
		out[t] = true
		for i := 0; i < t.NumField(); i++ {
			f := t.Field(i)
			if f.IsExported() {
				if _, inc := jsonFieldName(f); inc {
					collectNativeTypes(f.Type, out)
				}
			}
		}
	case reflect.Slice, reflect.Array, reflect.Map:
		collectNativeTypes(t.Elem(), out)
	}
}

func nativeObjectTypeName(t reflect.Type) string {
	for t.Kind() == reflect.Pointer {
		t = t.Elem()
	}
	pkg := t.PkgPath()
	if idx := strings.LastIndex(pkg, "/"); idx >= 0 {
		pkg = pkg[idx+1:]
	}
	if pkg == "" {
		return t.Name()
	}
	return pkg + "." + t.Name()
}
