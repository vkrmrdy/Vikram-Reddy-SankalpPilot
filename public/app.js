const form = document.querySelector("#question-form");
const answer = document.querySelector("#answer");

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const question = new FormData(form).get("question");
  fetch("/api/ask", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question }),
  })
    .then((response) => response.json())
    .then((result) => {
      answer.textContent = result.answer;
    })
    .catch(() => {
      answer.textContent = "Unable to reach the policy assistant.";
    });
});
