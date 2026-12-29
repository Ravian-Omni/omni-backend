from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


# omni_planner_response_format = {
#     "$defs": {
#         "Task": {
#             "type": "object",
#             "title": "Task",
#             "properties": {
#                 "task_id": {
#                     "title": "Task ID",
#                     "type": "integer"
#                 },
#                 "task": {
#                     "title": "Task",
#                     "type": "string"
#                 },
#                 "capability": {
#                     "title": "Capability",
#                     "type": "string",
#                     "enum": [
#                         "web_browser",
#                         "python_coder",
#                         "email_sender",
#                         "file_finder",
#                         "dashboard_server",
#                         "image_generator",
#                         "mac_os_use"
#                     ]
#                 },
#                 "status": {
#                     "title": "Status",
#                     "type": "string",
#                     "enum": ["pending", "in_progress", "completed"]
#                 },
#                 "details": {
#                     "title": "Details",
#                     "type": "string"
#                 }
#             },
#             "required": ["task_id", "task", "capability", "status", "details"]
#         }
#     },
#     "title": "PlannerResponse",
#     "type": "object",
#     "properties": {
#         "user_request": {
#             "title": "User Request",
#             "type": "string"
#         },
#         "breakdown": {
#             "title": "Breakdown",
#             "type": "array",
#             "items": {
#                 "$ref": "#/$defs/Task"
#             }
#         },
#         "overall_strategy": {
#             "title": "Overall Strategy",
#             "type": "string"
#         }
#     },
#     "required": ["user_request", "breakdown", "overall_strategy"]
# }


class Capability(str, Enum):
    """Enum for available agent capabilities."""

    LEAD_FINDER = "lead_finder"
    BUYER_FINDER = "buyer_finder"
    CONTACT_ENRICHER = "contact_enricher"
    CAMPAIGN_STRATEGIZER = "campaign_strategizer"
    CAMPAIGN_BUILDER = "campaign_builder"
    OUTREACH = "outreach"
    INBOX_AGENT = "inbox_agent"
    ML_ENGINEER = "ml_engineer"  # Data Analyst: reads and analyses the user's files
    PYTHON_DEVELOPER = "python_developer"
    WEB_SURFER = "web_surfer"
    COMPANY_RESEARCHER = "company_researcher"
    SIGNAL_PLAY = "signal_play"
    MEETING_PREP = "meeting_prep"
    RECOVERY_NOTE = "recovery_note"
    EMAIL_SENDER = "email_sender"
    MANUAL_VERIFICATION = "manual_verification"


class Status(str, Enum):
    """Enum for task execution status."""

    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class OverallStatus(str, Enum):
    """Enum for overall execution status."""

    PENDING = "pending"
    COMPLETED = "completed"


class Task(BaseModel):
    """Model for individual task representation."""

    task_id: int
    task: str
    capability: str = Field(..., description="The assign_as value of a capability from available_capabilities (e.g. lead_finder): a built-in agent, a connected-app specialist (starting with mcp_) or one of the user's own agents (starting with custom_)")
    status: Status
    details: str
    parallel: bool = Field(..., description="True only when the task can run at the same time as the task before it, needing nothing that one produces; false for the first task")
    estimated_time: str = Field(
        ...,
        description="The estimated time for completing this task, in hours (or minutes, depending on your preference). e.g., '2 hours', '30 minutes'",
    )
    # complete_response: str = Field(
    #     ...,
    #     description="The **full, exact** response returned by the agent that executed this task."
    #     "Do NOT summarize, truncate, or paraphrase any part of the response.",
    # )
    details_of_generated_files: str | None = None
    complete_location_generated_files: str | None = None


class PlannerResponse(BaseModel):
    """Model for planner agent response with task breakdown."""

    user_request: str
    breakdown: list[Task]
    overall_strategy: str
    overall_status: OverallStatus
    overall_estimated_time: str = Field(
        ...,
        description="Total estimated time, at most four words, e.g. '5 hours' or '90 minutes'. No sentences: it is shown in a narrow header.",
    )


# class QuestionType(str, Enum):
#     """Enumeration of question classification types."""
#     CONVERSATION = "conversation"
#     TASK_ORIENTED = "task_oriented"


# class ConfidenceLevel(str, Enum):
#     """Enumeration of confidence levels for classification."""
#     HIGH = "High"
#     MEDIUM = "Medium"
#     LOW = "Low"


# class QuestionClassification(BaseModel):
#     """
#     Pydantic model for question classification results.

#     This model represents the output of a classification agent that
#     determines whether a user question is conversational or task-oriented.
#     """

#     classification: QuestionType = Field(
#         ...,
#         description="The primary classification of the question",
#         example=QuestionType.CONVERSATION
#     )

#     confidence: ConfidenceLevel = Field(
#         ...,
#         description="Confidence level of the classification decision",
#         example=ConfidenceLevel.HIGH
#     )

#     reasoning: str = Field(
#         ...,
#         min_length=10,
#         max_length=500,
#         description="Brief explanation of the classification decision",
#         example="Simple greeting seeking casual interaction"
#     )

#     original_question: str = Field(
#         ...,
#         min_length=1,
#         description="The original user question being classified",
#         example="How are you doing today?"
#     )

#     complexity_score: Optional[int] = Field(
#         None,
#         ge=1,
#         le=10,
#         description="Optional complexity score from 1-10, where 1 is simple and 10 is highly complex"
#     )

#     suggested_response_type: Optional[str] = Field(
#         None,
#         description="Optional suggestion for how to respond to this type of question"
#     )


class QuestionType(str, Enum):
    """Enumeration of question classification types."""

    CONVERSATION = "conversation"
    TASK_ORIENTED = "task_oriented"


class ConfidenceLevel(str, Enum):
    """Enumeration of confidence levels for classification."""

    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"


class QuestionClassification(BaseModel):
    """Pydantic model for question classification results.

    IMPORTANT FOR LLM: When setting eta_minutes, use this mapping based on complexity_score:
    - complexity_score 1: "1-5 minutes"
    - complexity_score 2: "5-12 minutes"
    - complexity_score 3: "15-20 minutes"
    - complexity_score 4: "15-25 minutes"
    - complexity_score 5: "20-30 minutes"
    - complexity_score 6: "30-40 minutes"
    - complexity_score 7: "40-60 minutes"
    - complexity_score 8: "50-80 minutes"
    - complexity_score 9: "60-120 minutes"
    - complexity_score 10: "120-150 minutes"
    """

    classification: QuestionType = Field(
        ...,
        description="The primary classification of the question",
        example=QuestionType.CONVERSATION,
    )
    confidence: ConfidenceLevel = Field(
        ...,
        description="Confidence level of the classification decision",
        example=ConfidenceLevel.HIGH,
    )
    reasoning: str = Field(
        ...,
        min_length=10,
        max_length=500,
        description="Brief explanation of the classification decision",
        example="Simple greeting seeking casual interaction",
    )
    original_question: str = Field(
        ...,
        min_length=1,
        description="The complete original user question ",
        example="How are you doing today?",
    )

    complexity_score: int | None = Field(
        None,
        ge=1,
        le=10,
        description="Optional complexity score from 1-10, where 1 is simple and 10 is highly complex",
    )
    suggested_response_type: str | None = Field(
        None,
        description="Optional suggestion for how to respond to this type of question",
    )
    # eta_minutes: str | None = Field(
    #     None,
    #     description=(
    #         "Estimated time to complete the task. MUST correspond to complexity_score: "
    #         "1='1-5 minutes', 2='5-12 minutes', 3='15-20 minutes', 4='15-25 minutes', "
    #         "5='20-30 minutes', 6='30-40 minutes', 7='40-60 minutes', 8='50-80 minutes', "
    #         "9='60-120 minutes', 10='120-150 minutes'"
    #     ),
    #     example="15-20 minutes",
    # )

    # user_country_code: str = Field(
    #     ...,
    #     description=country["code"]
    # )
    # user_country_name: str = Field(
    #     ...,
    #     description=country["name"]
    # )


# Alternative: Create a mapping that you can reference in your LLM prompt
COMPLEXITY_TO_ETA = {
    1: "1-5 minutes",
    2: "5-12 minutes",
    3: "15-20 minutes",
    4: "15-25 minutes",
    5: "20-30 minutes",
    6: "30-40 minutes",
    7: "40-60 minutes",
    8: "50-80 minutes",
    9: "60-120 minutes",
    10: "120-150 minutes",
}


# Agent Caller Response format
# Define the exact structure you want
class FunctionCall(BaseModel):
    """Model for function call representation."""

    name: str
    arguments: str

    model_config = {"extra": "forbid"}
    # class Config:
    #     extra = "forbid"


class AgentCallerResponse(BaseModel):
    """Model for agent caller response with function calls."""

    function_calls: list[FunctionCall]

    # class Config:
    #     extra = "forbid"
    model_config = {"extra": "forbid"}


class Status(str, Enum):
    """Enum for process completion status."""

    COMPLETED = "COMPLETED"
    IN_PROGRESS = "IN_PROGRESS"
    FAILED = "FAILED"
    PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"


class SolutionStep(BaseModel):
    """Individual step in the problem-solving process."""

    step_number: int = Field(..., description="Sequential number of the step")
    step_title: str = Field(..., description="Title/name of the step")
    description: str = Field(
        ..., description="Detailed description of what happens in this step"
    )
    solution_details: str | None = Field(
        None, description="Detailed solution and process"
    )
    result: str | None = Field(None, description="Result of this step")


class FileOutput(BaseModel):
    """Information about generated files."""

    file_name: str = Field(..., description="Name of the generated file")
    file_type: str = Field(..., description="Type of file (txt, json, pdf, etc.)")
    file_path: str = Field(..., description="Complete path to the file")
    description: str | None = Field(None, description="Description of file contents")


class process_completion_response(BaseModel):
    """Pydantic model for process completion agent responses."""

    # Core task information
    task_id: int = Field(..., description="Unique identifier for the task")
    task: str = Field(..., description="Description of the mathematical problem/task")
    status: Status = Field(..., description="Current status of the task")

    # Solution process
    solution_steps: list[SolutionStep] = Field(
        default_factory=list, description="All steps taken to solve the problem"
    )

    # Results and details
    details: str = Field(..., description="General details about the solution process")
    detailed_result: str = Field(
        ..., description="Comprehensive result with all calculations"
    )

    # Final answers
    final_answers: list[str] = Field(
        default_factory=list, description="Final numerical or symbolic answers"
    )

    # File outputs
    details_of_generated_files: str | None = Field(
        None, description="Description of files that were generated"
    )
    complete_location_generated_files: str | None = Field(
        None, description="Complete path to directory containing generated files"
    )
    generated_files: list[FileOutput] = Field(
        default_factory=list, description="List of generated files with details"
    )

    # Summary and insights
    summary: str = Field(..., description="Summary of the problem-solving process")
    insights: list[str] = Field(
        default_factory=list, description="Key insights from the solution process"
    )
    learnings: list[str] = Field(
        default_factory=list, description="Learnings and observations"
    )

    # Additional metadata
    accuracy_notes: str | None = Field(
        None, description="Notes about solution accuracy and precision"
    )
    validation_performed: bool = Field(
        False, description="Whether the solution was validated"
    )

    @field_validator("solution_steps")
    @classmethod
    def validate_solution_steps(cls, v: list[SolutionStep]) -> list[SolutionStep]:
        """Validate that step numbers are sequential."""
        if v:
            step_numbers = [step.step_number for step in v]
            if step_numbers != list(range(1, len(step_numbers) + 1)):
                raise ValueError("Step numbers must be sequential starting from 1")
        return v

    @field_validator("final_answers")
    @classmethod
    def validate_final_answers(cls, v: list[str]) -> list[str]:
        """Validate that final answers are non-empty strings."""
        if v:
            for answer in v:
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("All final answers must be non-empty strings")
        return v

    @property
    def step_count(self) -> int:
        """Returns the total number of solution steps."""
        return len(self.solution_steps)

    @property
    def file_count(self) -> int:
        """Returns the total number of generated files."""
        return len(self.generated_files)

    def add_solution_step(
        self,
        step_title: str,
        description: str,
        equation_before: str | None = None,
        equation_after: str | None = None,
        calculation_details: str | None = None,
        result: str | None = None,
    ) -> None:
        """Helper method to add a solution step."""
        step_number = len(self.solution_steps) + 1
        step = SolutionStep(
            step_number=step_number,
            step_title=step_title,
            description=description,
            equation_before=equation_before,
            equation_after=equation_after,
            calculation_details=calculation_details,
            result=result,
        )
        self.solution_steps.append(step)

    def add_file_output(
        self,
        file_name: str,
        file_type: str,
        file_path: str,
        description: str | None = None,
    ) -> None:
        """Helper method to add a generated file."""
        file_output = FileOutput(
            file_name=file_name,
            file_type=file_type,
            file_path=file_path,
            description=description,
        )
        self.generated_files.append(file_output)

    def add_insight(self, insight: str) -> None:
        """Helper method to add an insight."""
        if insight and insight.strip():
            self.insights.append(insight.strip())

    def add_learning(self, learning: str) -> None:
        """Helper method to add a learning."""
        if learning and learning.strip():
            self.learnings.append(learning.strip())


#############################################
# User verification (clarifier) response    #
#############################################


class ClarifyOption(BaseModel):
    """One selectable answer."""

    label: str
    value: str


class ClarifyQuestion(BaseModel):
    """One question shown to the user as a form field."""

    id: str = Field(..., description="snake_case key for the answer, e.g. geography")
    label: str = Field(..., description="The question, short and specific")
    type: Literal["text", "choice", "multi_choice"]
    options: list[ClarifyOption] = Field(default_factory=list, description="Choices for choice/multi_choice")
    default: str | None = Field(None, description="Pre-filled answer or the option value selected by default")
    required: bool = False
    help: str | None = Field(None, description="One line on why it matters or what a good answer looks like")


class ClarifierResponse(BaseModel):
    """What the user must confirm before work starts (or a decision mid-way)."""

    needs_input: bool = Field(..., description="False when the request can be planned without asking")
    intro: str = Field(..., description="One or two sentences: what was understood and what will happen next")
    questions: list[ClarifyQuestion] = Field(default_factory=list, description="At most 6")
    assumptions: list[str] = Field(default_factory=list, description="What will be assumed or cannot be done, stated plainly")
