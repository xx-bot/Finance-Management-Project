package extraction

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"

	"pocketledger/backend/internal/domain"
)

type OCRia struct {
	endpoint, token string
	client          *http.Client
}

func NewOCRia(baseURL, token string) (*OCRia, error) {
	if baseURL == "" {
		return &OCRia{}, nil
	}
	endpoint, err := url.Parse(baseURL)
	if err != nil || endpoint.Hostname() == "" || (endpoint.Scheme != "http" && endpoint.Scheme != "https") ||
		endpoint.User != nil || endpoint.ForceQuery || endpoint.RawQuery != "" || endpoint.Fragment != "" {
		return nil, fmt.Errorf("OCRIA_URL must be an HTTP or HTTPS base URL without credentials, query or fragment")
	}
	if token == "" {
		return nil, fmt.Errorf("set OCRIA_TOKEN to use the OCRia-1 worker")
	}
	return &OCRia{
		endpoint: strings.TrimRight(endpoint.String(), "/") + "/extract",
		token:    token,
		client: &http.Client{
			Timeout:       110 * time.Second,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse },
		},
	}, nil
}

func (o *OCRia) Configured() bool { return o.endpoint != "" }

func (o *OCRia) Extract(ctx context.Context, image []byte, mime string) (Result, error) {
	if !o.Configured() {
		return Result{}, &Error{503, "The OCRia-1 worker is not configured."}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, o.endpoint, bytes.NewReader(image))
	if err != nil {
		return Result{}, err
	}
	req.Header.Set("Authorization", "Bearer "+o.token)
	req.Header.Set("Content-Type", mime)
	response, err := o.client.Do(req)
	if err != nil {
		return Result{}, &Error{502, "Could not reach OCRia-1. Try again later."}
	}
	defer response.Body.Close()
	switch response.StatusCode {
	case http.StatusOK:
	case http.StatusBadRequest, http.StatusRequestEntityTooLarge, http.StatusUnsupportedMediaType:
		return Result{}, &Error{400, "OCRia-1 could not read the uploaded image."}
	case http.StatusUnauthorized, http.StatusForbidden:
		return Result{}, &Error{503, "The OCRia-1 worker rejected the backend configuration."}
	case http.StatusTooManyRequests:
		return Result{}, &Error{429, "OCRia-1 is busy. Try again shortly."}
	default:
		return Result{}, &Error{502, "OCRia-1 could not complete extraction."}
	}
	const maxResponse = 4 * 1024 * 1024
	data, err := io.ReadAll(io.LimitReader(response.Body, maxResponse+1))
	var decoded struct {
		Receipt      json.RawMessage `json:"receipt"`
		OutputTokens *int64          `json:"output_tokens"`
	}
	if err != nil || len(data) > maxResponse || domain.DecodeJSON(data, &decoded) != nil {
		return Result{}, &Error{502, "OCRia-1 returned an unreadable response."}
	}
	receipt, err := domain.ParseReceipt(decoded.Receipt)
	if err != nil {
		return Result{}, &Error{502, "OCRia-1 returned invalid receipt JSON."}
	}
	return Result{Receipt: receipt, Provider: "ocria", Model: "ocria-1",
		Usage: map[string]*int64{"output_tokens": decoded.OutputTokens}}, nil
}
