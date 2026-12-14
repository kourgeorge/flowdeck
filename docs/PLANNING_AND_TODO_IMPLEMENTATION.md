# Planning and Todo List Implementation

## Overview

This document describes the planning and todo list management system added to the FlowDeck chat agent, enabling it to handle long-horizon tasks with structured planning (the plan is shown, then run straight away) and progress tracking.

## Architecture

### State Extensions

The `AgentState` TypedDict has been extended with the following fields:

```python
# Planning & Todo Management
task_type: Optional[str]           # "simple" | "complex" | "long-horizon"
planning_phase: Optional[str]      # "analyzing" | "planning" | "executing" | "completed"
todo_list: Optional[List[Dict]]    # List of todo items with status and metadata
current_step: Optional[int]        # Index of current step (0-based)
plan_approved: bool                # Set to True when the plan starts running (no user question is asked)
discoveries: Optional[List[str]]   # New findings during execution
```

### Todo Item Structure

Each todo item in the `todo_list` contains:

```python
{
    "id": int,                              # Unique identifier
    "description": str,                     # Clear, actionable description
    "status": str,                          # "pending" | "in_progress" | "completed" | "blocked"
    "dependencies": List[int],              # IDs of prerequisite tasks
    "estimated_complexity": str,            # "low" | "medium" | "high"
    "expected_tools": List[str],            # Tools/skills expected to use
    "verification": str,                    # How to verify completion
    "actual_tools_used": List[str]          # Tools actually used (populated during execution)
}
```

## Graph Flow

The updated graph flow is:

```
START → planning → (plan_approval if long-horizon | skill_router otherwise)
                ↓
        plan_approval → skill_router (always, same turn)
                ↓
        skill_router → (skill_node if matched | call_model for ReAct)
                ↓
        skill_node → (llm_synthesize if succeeded | call_model if failed)
                ↓
        call_model ⇄ tool_node (ReAct loop)
                ↓
              END
```

## New Nodes

### 1. `planning_node`

**Purpose**: Analyzes task complexity and creates execution plans for long-horizon tasks.

**Process**:
1. Extracts last user message
2. Uses LLM to classify task complexity (simple/complex/long-horizon)
3. For long-horizon tasks, creates detailed todo list
4. Returns state updates with task_type, planning_phase, and todo_list

**Task Classification**:
- **Simple**: Single-step queries (e.g., "What's AAPL's price?")
- **Complex**: Multi-step analysis, no plan shown (e.g., "Compare AAPL and MSFT")
- **Long-horizon**: Multi-phase tasks requiring planning (e.g., "Create comprehensive investment strategy")

### 2. `plan_approval_node`

**Purpose**: Shows the plan to the user, then runs it straight away in the same turn. It never waits for an answer. Each chat turn starts with fresh state, so a plan could not survive until the user replied. The old check also cancelled requests that merely contained "no" (such as "economy").

**Process**:
1. Formats todo list for user display
2. Emits AIMessage with formatted plan
3. Sets planning_phase to "executing" and plan_approved to True
4. The graph moves on to `skill_router` in the same turn

## SSE Event Types

New Server-Sent Events for planning:

```typescript
// Plan created
{
  "type": "plan_created",
  "todos": TodoItem[],
  "task_type": "long-horizon"
}

// Task complexity analysis
{
  "type": "thinking",
  "content": "Analyzing task complexity..." | "Task classified as {type}, proceeding..."
}
```

## Helper Functions

### `_analyze_task_complexity(llm, user_message)`

Uses LLM to classify task complexity based on:
- Number of distinct steps required
- Multiple data sources needed
- Iterative refinement requirements

Returns:
```python
{
    "complexity": "simple|complex|long-horizon",
    "reasoning": "brief explanation",
    "estimated_steps": int,
    "requires_planning": bool
}
```

### `_create_task_plan(llm, user_message, state)`

Creates detailed execution plan for long-horizon tasks.

Inputs:
- User message
- Available tools and skills
- Current state context

Returns:
```python
{
    "todos": List[TodoItem],
    "explanation": "Brief overview for user",
    "estimated_duration": "e.g., '2-3 minutes'"
}
```

### `_format_plan_for_user(todo_list)`

Formats todo list as readable markdown for user display:

```
⏳ **Step 1**: Analyze user's portfolio holdings
   *Complexity: medium*

⏳ **Step 2**: Fetch market data for all holdings
   *Depends on: Step 1*
   *Complexity: low*

...
```

## Usage Examples

### Example 1: Simple Query (No Planning)

**User**: "What's AAPL's current price?"

**Flow**:
1. `planning_node` → classifies as "simple"
2. Skips the plan step
3. Routes directly to `skill_router` → `call_model`
4. Returns answer immediately

### Example 2: Long-Horizon Task (With Planning)

**User**: "Create a comprehensive investment strategy for a tech-focused portfolio with risk analysis and sector allocation recommendations"

**Flow**:
1. `planning_node` → classifies as "long-horizon"
2. Creates plan with 5-7 steps
3. `plan_approval_node` → shows the plan to the user
4. Runs straight on, in the same turn
5. Returns comprehensive analysis

## Integration Points

### Backend (`backend/services/chat_service.py`)

The `ChatService` class automatically handles planning events through the existing streaming infrastructure. No changes needed - the new SSE events are automatically forwarded to the frontend.

### Frontend Integration

To display planning UI, add handlers for new event types:

```typescript
// In your SSE event handler
if (event.type === 'plan_created') {
  // Display todo list UI
  displayTodoList(event.todos);
}

```

## Testing

Run the test suite:

```bash
python test_planning.py
```

Tests verify:
- ✓ State structure includes planning fields
- ✓ Graph compiles with new nodes
- ✓ Agent can be instantiated
- ✓ Planning nodes are integrated

## Future Enhancements

### Phase 2 (Not Yet Implemented)

1. **Step Execution Node**: Execute todo items sequentially with dependency checking
2. **Dynamic Plan Updates**: Modify plan based on discoveries during execution
3. **Progress Persistence**: Save/restore plans across sessions
4. **Plan Templates**: Pre-defined plans for common tasks
5. **Parallel Execution**: Execute independent steps concurrently

### Frontend Components

1. **TodoListPanel**: Visual todo list with status indicators
2. **PlanCard**: Shows the plan in the chat
3. **ProgressTracker**: Real-time progress visualization
4. **DiscoveryFeed**: Stream of new findings during execution

## Configuration

No additional configuration required. The planning system uses the existing LLM configuration from `ai_engine/llm_provider.py`.

## Performance Considerations

- **Token Usage**: Planning adds 1-2 LLM calls for long-horizon tasks
- **Latency**: ~2-3 seconds for plan creation
- **Caching**: Plans are not cached (each request creates fresh plan)

## Troubleshooting

### Issue: Plans not being created

**Check**:
1. LLM is properly configured
2. User message is sufficiently complex
3. Check logs for `planning_node` output

### Issue: Plan is shown but not run

**Check**:
1. `plan_approval` has an edge to `skill_router` in `ai_engine/agent/graph.py`
2. Logs show the "Plan ready, starting execution..." thinking event

## References

- Inspired by Roo-Code's issue-fixer mode workflow
- LangGraph documentation: https://langchain-ai.github.io/langgraph/
- AgentSkills.io standard for skill discovery

---

**Implementation Date**: 2026-03-02  
**Author**: Bob (AI Assistant)  
**Status**: Phase 1 Complete (Planning)