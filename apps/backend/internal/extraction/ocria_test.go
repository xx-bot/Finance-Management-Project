package extraction

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestOCRiaReceiptResponse(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil || string(body) != "receipt image" || r.Method != http.MethodPost || r.URL.Path != "/extract" ||
			r.Header.Get("Authorization") != "Bearer worker-token" || r.Header.Get("Content-Type") != "image/png" {
			t.Error("unexpected OCRia worker request")
			http.Error(w, "unexpected request", http.StatusBadRequest)
			return
		}
		fmt.Fprint(w, `{"receipt":{"merchant":"Corner Shop","category":"other","items":[{"description":"Tea","quantity":"1","unit_price":null,"line_total":"4.50","sub_items":[],"category":"other"}],"total":"4.50"},"output_tokens":42}`)
	}))
	defer server.Close()
	extractor, err := NewOCRia(server.URL, "worker-token")
	if err != nil {
		t.Fatal(err)
	}
	result, err := extractor.Extract(context.Background(), []byte("receipt image"), "image/png")
	if err != nil {
		t.Fatal(err)
	}
	if result.Provider != "ocria" || result.Model != "ocria-1" || result.Receipt.Total == nil ||
		*result.Receipt.Total != "4.50" || len(result.Receipt.Items) != 1 || result.Receipt.Items[0].Category != "other" ||
		result.Usage["output_tokens"] == nil || *result.Usage["output_tokens"] != 42 {
		t.Fatalf("unexpected result: %+v", result)
	}
}

func TestOCRiaRejectsInvalidWorkerResult(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, `{"receipt":{"merchant":null,"category":"other","items":null,"total":"4.50"}}`)
	}))
	defer server.Close()
	extractor, err := NewOCRia(server.URL, "worker-token")
	if err != nil {
		t.Fatal(err)
	}
	_, err = extractor.Extract(context.Background(), nil, "image/png")
	var upstream *Error
	if !errors.As(err, &upstream) || upstream.Status != http.StatusBadGateway {
		t.Fatalf("expected 502 for invalid worker result, got %v", err)
	}
}
