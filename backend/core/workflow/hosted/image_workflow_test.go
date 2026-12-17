package hosted

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"lazymind/core/common/orm"
	workflowcore "lazymind/core/workflow"
	"lazymind/core/workflow/controlstore"
	"lazymind/core/workflow/executor"
	"lazymind/core/workflow/graphengine"
	"lazymind/core/workflow/graphsnapshot"
)

// MCP completion does not supply a next step. Exercise both choices through the
// pinned image workflow, including the two reviews performed by the CI user.
func TestHostedImageWorkflowReview(t *testing.T) {
	read := func(t *testing.T, name string) []byte {
		t.Helper()
		data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "workflows", "image-workflow", name))
		if err != nil {
			t.Fatal(err)
		}
		return data
	}
	compiled := graphengine.Compile(string(read(t, "workflow.yaml")), string(read(t, "scenario/state.yml")),
		string(read(t, "scenario/scenario.md")), graphengine.ProfilePublish)
	if !compiled.Valid || compiled.Graph == nil {
		t.Fatal(compiled.Diagnostics)
	}
	graph := compiled.Graph
	for _, tc := range []struct {
		route, output, continuation string
		ready                       []string
	}{
		{"CREATE_NEW", "generated_image_output", "completed", nil},
		{"CREATE_ANIMATED", "generated_first_frame", "continue", []string{"enhance_image"}},
	} {
		t.Run(tc.route, func(t *testing.T) {
			must := func(err error) {
				t.Helper()
				if err != nil {
					t.Fatal(err)
				}
			}
			s, db := prepareControlledService(t)
			must(db.AutoMigrate(&orm.WorkflowResource{}))
			must(db.Create(&orm.WorkflowResource{ID: "resource-1", WorkflowRef: "builtin:image-workflow",
				WorkflowID: "image-workflow", OwnerScope: "builtin", SourceType: "builtin", Status: "active",
				HeadRevisionID: "revision-1", RelativeRoot: "image-workflow"}).Error)
			must(db.Model(&orm.WorkflowRevision{}).Where("id = ?", "revision-1").Updates(map[string]any{
				"compiled_graph": graph.JSON(), "graph_hash": graph.GraphHash, "graph_schema_version": graph.SchemaVersion}).Error)
			must(db.Model(&orm.WorkflowSession{}).Where("id = ?", "session-1").Updates(map[string]any{
				"plugin_id": "image-workflow", "plugin_ref": "builtin:image-workflow", "graph_hash": graph.GraphHash,
				"control_binding_json": `{"provider":"workbuddy"}`}).Error)
			must(db.Model(&orm.WorkflowSessionStep{}).Where("id = ?", "attempt-1").Updates(map[string]any{
				"step_id": "analyze_subject", "executor_host": HostName, "review_required": false}).Error)
			for _, name := range append([]string{"workflow.yaml"}, graph.Nodes["generate_image"].Execution.Skills...) {
				body := read(t, name)
				hash := controlstore.Hash(body)
				must(db.Create(&orm.WorkflowBlob{Hash: hash, Content: body, Size: int64(len(body))}).Error)
				must(db.Create(&orm.WorkflowRevisionEntry{RevisionID: "revision-1", Path: name, EntryType: "file", BlobHash: &hash}).Error)
			}
			ctx := t.Context()
			controller := workflowcore.WorkflowControlService{DB: db}
			var state *controlstore.Snapshot
			run := func(step string, outputs ...executor.Artifact) {
				t.Helper()
				id := "attempt-1"
				if state != nil {
					begin, err := controller.Execute(ctx, "owner", "session-1", workflowcore.WorkflowControlCommand{
						CommandID: "begin-" + step, Kind: "begin", StepID: step, StateVersion: state.StateVersion})
					must(err)
					id = begin.Receipt.ExecutionID
				}
				grant, err := s.Begin(ctx, "owner", "session-1", id)
				must(err)
				result, err := publishAndComplete(s, ctx, "owner", "session-1", id, testCompletion{
					Outcome: "succeeded", ExecutionHandle: grant.ExecutionHandle, Artifacts: outputs})
				must(err)
				state = result.Control
				if step == "analyze_subject" {
					return
				}
				if state.Continuation != "awaiting_user" {
					t.Fatalf("%s did not wait for review: %s", step, state.Continuation)
				}
				for _, review := range state.Reviews {
					if review.Status == "pending" && review.StepID == step {
						approved, err := controller.Execute(ctx, "owner", "session-1", workflowcore.WorkflowControlCommand{
							CommandID: "approve-" + step, Kind: "confirm_and_continue", StateVersion: state.StateVersion,
							ReviewID: review.ID, ReviewVersion: review.Version, ManifestHash: review.ManifestHash})
						must(err)
						state = approved.Control
						return
					}
				}
				t.Fatalf("no pending review for %s", step)
			}
			text := func(slot, body string) executor.Artifact {
				data, err := json.Marshal(body)
				must(err)
				return executor.Artifact{Slot: slot, ContentType: "text", Seq: 1, Value: data}
			}
			run("analyze_subject", text("subject_analysis", "White cat."),
				text("workflow_routing", "WORKFLOW: "+tc.route+"\nREQUIRES: image_generator\n"))
			run("optimize_prompt", text("prompt_used", "White cat, no captions."))
			image := executor.Artifact{Slot: "generated_base_image", ContentType: "image", Seq: 1, Value: json.RawMessage(`"/static-files/ai_generated/cat.png"`)}
			output := image
			output.Slot = tc.output
			run("generate_image", image, output)

			var session orm.WorkflowSession
			must(db.First(&session, "id = ?", "session-1").Error)
			snapshot, err := graphsnapshot.Load(db, session, graph)
			must(err)
			projection := graphengine.Project(graph, snapshot)
			done := tc.continuation == "completed"
			if state.Continuation != tc.continuation || projection.Completed != done || projection.EndReached != done ||
				!slices.Equal(projection.Ready, tc.ready) || len(projection.Blocked) != 0 {
				t.Fatalf("after review: continuation=%s end_reached=%v completed=%v ready=%v blocked=%v",
					state.Continuation, projection.EndReached, projection.Completed, projection.Ready, projection.Blocked)
			}
		})
	}
}
