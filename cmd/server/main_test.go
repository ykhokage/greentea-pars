package main

import (
	"reflect"
	"testing"
)

func TestProfileLayoutsAndLinks(t *testing.T) {
	count = 512
	for _, tc := range []struct {
		name     string
		pointers int
		kind     reflect.Type
	}{
		{"scalar", 0, reflect.TypeOf(scalar{})},
		{"sparse", 1, reflect.TypeOf(sparseObject{})},
		{"balanced", 2, reflect.TypeOf(balancedObject{})},
		{"linked", 4, reflect.TypeOf(linked{})},
		{"dense", 4, reflect.TypeOf(linked{})},
	} {
		t.Run(tc.name, func(t *testing.T) {
			profile, pointerCount = tc.name, tc.pointers
			a := reflect.ValueOf(alloc(5))
			if a.Len() != count || a.Type().Elem().Elem() != tc.kind || tc.kind.Size() != 64 {
				t.Fatalf("wrong layout %v", a.Type())
			}
			for i := 0; i < a.Len(); i++ {
				v := a.Index(i).Elem()
				f := v.FieldByName("P")
				if tc.pointers == 0 {
					if f.IsValid() {
						t.Fatal("unexpected pointer array")
					}
					continue
				}
				if !f.IsValid() || f.Len() != tc.pointers || f.Type().Elem().Kind() != reflect.Pointer {
					t.Fatal("wrong pointer layout")
				}
				for j := 0; j < f.Len(); j++ {
					target := i + j + 1
					if tc.name == "dense" {
						target = i*17 + j*97 + 1
					}
					if f.Index(j).Pointer() != a.Index(target%count).Pointer() {
						t.Fatal("wrong link")
					}
				}
			}
		})
	}
}
